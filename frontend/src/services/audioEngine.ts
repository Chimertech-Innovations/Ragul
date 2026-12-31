import type { SpeechLanguage, VoiceMode } from '../store/useRagulStore';

/** Minimal strict types for the browser Web Speech API (no `any`). */
interface SpeechRecognitionAlternativeLike {
  readonly transcript: string;
}

interface SpeechRecognitionResultLike {
  readonly length: number;
  readonly [index: number]: SpeechRecognitionAlternativeLike;
}

interface SpeechRecognitionResultListLike {
  readonly length: number;
  readonly [index: number]: SpeechRecognitionResultLike;
}

interface SpeechRecognitionEventLike extends Event {
  readonly results: SpeechRecognitionResultListLike;
}

interface SpeechRecognitionErrorEventLike extends Event {
  readonly error: string;
}

interface SpeechRecognitionInstance {
  continuous: boolean;
  interimResults: boolean;
  lang: string;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  onerror: ((event: SpeechRecognitionErrorEventLike) => void) | null;
  onend: (() => void) | null;
  start: () => void;
  abort: () => void;
}

type SpeechRecognitionConstructor = new () => SpeechRecognitionInstance;

interface WindowWithAudioApis extends Window {
  SpeechRecognition?: SpeechRecognitionConstructor;
  webkitSpeechRecognition?: SpeechRecognitionConstructor;
  AudioContext?: typeof AudioContext;
  webkitAudioContext?: typeof AudioContext;
}

interface SpeechSynthesisErrorEventLike extends SpeechSynthesisEvent {
  readonly error?: string;
}

interface WsServerMessage {
  type?: string;
  status?: string;
  text?: string;
  response_text?: string;
  language?: string;
  code?: string;
  message?: string;
  tool_meta?: Record<string, unknown> | null;
}

export interface AudioControllerCallbacks {
  onInterruption: () => void;
  onTranscript: (text: string, lang: string) => void;
  onAssistantResponse: (text: string, toolMeta: Record<string, unknown> | null) => void;
  onAudioCaptured?: (blob: Blob, filename: string) => void;
  onAudioLevel?: (level: number) => void;
  onClapWake?: () => void;
  onSilenceEnd?: () => void;
  onSpeechEnd?: (shouldAutoResume: boolean) => void;
  onNoiseAlert?: (msg: string) => void;
  onVadStatus?: (status: string) => void;
  onError?: (message: string) => void;
}

const SILENCE_ENDPOINT_MS = 800;
const DUPLICATE_SUPPRESSION_MS = 5500;
const POST_SPEECH_GRACE_MS = 300;
const RECOGNITION_RESTART_DELAY_MS = 120;
const VOICE_LOAD_FALLBACK_MS = 150;
const KEEP_ALIVE_INTERVAL_MS = 4500;
const WS_NOISE_GATE_RMS = 0.005;
const SPEECH_ONSET_RMS = 0.005;
const SPEECH_ONSET_PEAK = 0.025;
const BARGE_IN_RMS = 0.06;
const BARGE_IN_FRAMES = 3;
const LEVEL_POLL_INTERVAL_MS = 50;
const MAX_GET_TTS_URL_LENGTH = 1800;
const MIN_AUDIO_BLOB_BYTES = 256;

export function mapLanguageToBcp47(lang?: string): string {
  const key = (lang || 'auto').trim().toLowerCase();
  if (key === 'ta' || key === 'tamil' || key === 'tanglish') return 'ta-IN';
  if (key === 'hi' || key === 'hindi' || key === 'hinglish') return 'hi-IN';
  return 'en-IN';
}

function normalizeAudioUrl(rawUrl: string): string {
  try {
    const parsed = new URL(rawUrl, window.location.origin);
    if (parsed.pathname === '/api/tts') {
      // Route /api/tts through the active origin/Vite proxy to avoid host/CORS mismatches.
      return `${parsed.pathname}${parsed.search}`;
    }
    return rawUrl;
  } catch {
    return rawUrl;
  }
}

function pickRecorderMimeType(): { mimeType?: string; ext: string } {
  if (typeof MediaRecorder === 'undefined') {
    return { ext: 'webm' };
  }
  const candidates: Array<{ mime: string; ext: string }> = [
    { mime: 'audio/webm;codecs=opus', ext: 'webm' },
    { mime: 'audio/webm', ext: 'webm' },
    { mime: 'audio/ogg;codecs=opus', ext: 'ogg' },
    { mime: 'audio/mp4', ext: 'm4a' },
  ];
  for (const c of candidates) {
    if (MediaRecorder.isTypeSupported(c.mime)) {
      return { mimeType: c.mime, ext: c.ext };
    }
  }
  return { ext: 'webm' };
}

/**
 * Native Audio Streamer & Voice Controller
 * - Strict Manual (default) vs Hands-free voice mode gating
 * - Never auto-unmutes or restarts mic after TTS playback in manual mode
 * - MediaRecorder fallback uploads captured audio to POST /api/chat/audio when SpeechRecognition is empty
 * - Language-aware recognition.lang (ta-IN / hi-IN / en-IN) and HTMLAudioElement /api/tts playback
 * - Full timer, listener, AudioContext, MediaRecorder, and MediaStream track cleanup
 */
export class AudioController {
  private audioContext: AudioContext | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private mediaStream: MediaStream | null = null;
  private processorNode: ScriptProcessorNode | null = null;
  private analyserNode: AnalyserNode | null = null;
  private mediaRecorder: MediaRecorder | null = null;
  private stopActiveRecorderFn: ((submitAudio: boolean) => void) | null = null;
  private socket: WebSocket | null = null;
  private recognition: SpeechRecognitionInstance | null = null;

  private onInterruptionCallback: (() => void) | null = null;
  private onTranscriptCallback: ((text: string, lang: string) => void) | null = null;
  private onAssistantResponseCallback:
    | ((text: string, toolMeta: Record<string, unknown> | null) => void)
    | null = null;
  private onAudioCapturedCallback: ((blob: Blob, filename: string) => void) | null = null;
  private onAudioLevelCallback: ((level: number) => void) | null = null;
  private onClapWakeCallback: (() => void) | null = null;
  private onSilenceEndCallback: (() => void) | null = null;
  private onSpeechEndCallback: ((shouldAutoResume: boolean) => void) | null = null;
  private onNoiseAlertCallback: ((msg: string) => void) | null = null;
  private onVadStatusCallback: ((status: string) => void) | null = null;
  private onErrorCallback: ((message: string) => void) | null = null;

  private voiceMode: VoiceMode = 'manual';
  private selectedLanguage: SpeechLanguage = 'auto';
  private userManuallyMuted = true;
  private isDestroyed = false;

  public isSynthesizing = false;
  public isListening = false;
  public isSpeakingDetected = false;

  private speechStartTime = 0;
  private lastClapTime = 0;
  private lastNoiseAlertTime = 0;
  private highNoiseCounter = 0;
  private voiceInterruptionFrames = 0;
  private lastSentTranscript = '';
  private lastTranscriptTime = 0;
  private accumulatedSpeech = '';
  private isDispatchingTurn = false;
  private turnTranscriptDelivered = false;
  private speechDetectedInTurn = false;
  private turnMaxRms = 0;
  private turnMaxPeak = 0;
  private levelPollTimer: ReturnType<typeof setInterval> | null = null;
  private handsfreeSilenceTimer: ReturnType<typeof setTimeout> | null = null;

  private speechDebounceTimer: ReturnType<typeof setTimeout> | null = null;
  private speechKeepAliveTimer: ReturnType<typeof setInterval> | null = null;
  private recognitionRestartTimer: ReturnType<typeof setTimeout> | null = null;
  private postSpeechTimer: ReturnType<typeof setTimeout> | null = null;
  private voiceLoadFallbackTimer: ReturnType<typeof setTimeout> | null = null;
  private activeUtterance: SpeechSynthesisUtterance | null = null;
  private activeAudioElement: HTMLAudioElement | null = null;
  private activeObjectUrl: string | null = null;
  private playbackToken = 0;
  private suppressAutoResumeForCurrentPlayback = false;
  private cachedVoices: SpeechSynthesisVoice[] = [];
  private voicesChangedHandler: (() => void) | null = null;

  constructor() {
    this.initSpeechRecognition();
    this.initVoices();
  }

  public setVoiceMode(mode: VoiceMode): void {
    this.voiceMode = mode;
    if (mode === 'manual') {
      this.clearAutoTimers();
      if (this.isListening || this.mediaStream || this.socket) {
        this.stopStreaming({ userInitiated: true, submitAudio: false });
      } else {
        this.userManuallyMuted = true;
      }
    }
  }

  public getVoiceMode(): VoiceMode {
    return this.voiceMode;
  }

  public setLanguage(lang: SpeechLanguage): void {
    this.selectedLanguage = lang;
    const bcp47 = mapLanguageToBcp47(lang);
    if (this.recognition) {
      this.recognition.lang = bcp47;
    }
    console.log('[AudioController] Recognition language updated:', lang, '->', bcp47);
  }

  public canAutoResumeListening(): boolean {
    return !this.isDestroyed && this.voiceMode === 'handsfree' && !this.userManuallyMuted;
  }

  public resumeAudioContext(): void {
    if (this.audioContext && this.audioContext.state === 'suspended') {
      void this.audioContext
        .resume()
        .then(() => {
          console.log('[AudioController] AudioContext resumed:', this.audioContext?.state);
        })
        .catch((err: unknown) => {
          console.warn('[AudioController] AudioContext resume failed:', err);
        });
    }
  }

  private clearAutoTimers(): void {
    if (this.speechDebounceTimer !== null) {
      clearTimeout(this.speechDebounceTimer);
      this.speechDebounceTimer = null;
    }
    if (this.handsfreeSilenceTimer !== null) {
      clearTimeout(this.handsfreeSilenceTimer);
      this.handsfreeSilenceTimer = null;
    }
    if (this.recognitionRestartTimer !== null) {
      clearTimeout(this.recognitionRestartTimer);
      this.recognitionRestartTimer = null;
    }
    if (this.postSpeechTimer !== null) {
      clearTimeout(this.postSpeechTimer);
      this.postSpeechTimer = null;
    }
    if (this.voiceLoadFallbackTimer !== null) {
      clearTimeout(this.voiceLoadFallbackTimer);
      this.voiceLoadFallbackTimer = null;
    }
  }

  private clearKeepAliveTimer(): void {
    if (this.speechKeepAliveTimer !== null) {
      clearInterval(this.speechKeepAliveTimer);
      this.speechKeepAliveTimer = null;
    }
  }

  private clearLevelPollTimer(): void {
    if (this.levelPollTimer !== null) {
      clearInterval(this.levelPollTimer);
      this.levelPollTimer = null;
    }
  }

  private cleanupAudioElement(): void {
    if (this.activeAudioElement) {
      const el = this.activeAudioElement;
      this.activeAudioElement = null;
      el.onended = null;
      el.onerror = null;
      el.onpause = null;
      try {
        el.pause();
        el.removeAttribute('src');
        el.load();
      } catch {
        // Ignore audio element teardown errors.
      }
    }
    if (this.activeObjectUrl) {
      try {
        URL.revokeObjectURL(this.activeObjectUrl);
      } catch {
        // Ignore revoke errors.
      }
      this.activeObjectUrl = null;
    }
  }

  public cleanTextForSpeech(text: string): string {
    if (!text) return '';
    return text
      .replace(
        /[\p{Extended_Pictographic}\u{1F300}-\u{1F9FF}\u{2600}-\u{26FF}\u{2700}-\u{27BF}\u{1F600}-\u{1F64F}\u{1F680}-\u{1F6FF}]/gu,
        ''
      )
      .replace(/\*\*/g, '')
      .replace(/\*/g, '')
      .replace(/#{1,6}\s*/g, '')
      .replace(/`{1,3}[\s\S]*?`{1,3}/g, '')
      .replace(/[•▸►▪■]/g, '')
      .replace(/[-_]{3,}/g, '')
      .replace(/\[(.*?)\]\([^)]*\)/g, '$1')
      .replace(/\(https?:\/\/[^)]*\)/gi, '')
      .replace(/https?:\/\/\S+/gi, '')
      .replace(/[ \t]+/g, ' ')
      .replace(/\n+/g, '. ')
      .trim();
  }

  private initVoices(): void {
    if (typeof window === 'undefined' || !('speechSynthesis' in window)) return;
    const load = () => {
      const voices = window.speechSynthesis.getVoices();
      if (voices && voices.length > 0) {
        this.cachedVoices = voices;
      }
    };
    load();
    this.voicesChangedHandler = load;
    window.speechSynthesis.onvoiceschanged = load;
  }

  private pickVoiceForLanguage(langBcp47: string): SpeechSynthesisVoice | null {
    if (typeof window === 'undefined' || !('speechSynthesis' in window)) return null;
    let voices = this.cachedVoices;
    if (!voices || voices.length === 0) {
      voices = window.speechSynthesis.getVoices() || [];
      if (voices.length > 0) {
        this.cachedVoices = voices;
      }
    }
    if (voices.length === 0) return null;

    const femaleMarkers = [
      'pallavi', 'swara', 'neerja', 'zira', 'susan', 'heera', 'veena', 'eva',
      'jenny', 'aria', 'samantha', 'victoria', 'karen', 'moira', 'hazel',
      'catherine', 'linda', 'lucy', 'anamika', 'priya', 'shruti', 'sunita',
      'radha', 'alva', 'kendra', 'female', 'woman', 'google us english',
      'standard-a', 'standard-c', 'standard-e', 'standard-f', 'standard-g', 'standard-h',
    ];
    const maleMarkers = [
      'prabhat', 'valluvar', 'madhur', 'david', 'mark', 'george', 'ravi',
      'hemant', 'guy', 'male', 'uk english male', 'standard-b', 'standard-d',
      'standard-j', 'wavenet-b', 'wavenet-d',
    ];

    const isFemale = (v: SpeechSynthesisVoice): boolean => {
      const lower = v.name.toLowerCase();
      return femaleMarkers.some((m) => lower.includes(m));
    };
    const isMale = (v: SpeechSynthesisVoice): boolean => {
      const lower = v.name.toLowerCase();
      return !isFemale(v) && maleMarkers.some((m) => lower.includes(m));
    };

    const targetLower = langBcp47.toLowerCase();
    const targetPrefix = targetLower.split('-')[0];
    const exactPool = voices.filter((v) => v.lang.toLowerCase() === targetLower);
    const prefixPool = voices.filter((v) => v.lang.toLowerCase().startsWith(targetPrefix));

    // Strictly prefer a male voice across exact locale first, then same language family
    // (avoids picking female en-IN Heera when male en-US David/Mark is available on Windows).
    const exactMale = exactPool.find(isMale);
    if (exactMale) return exactMale;

    const prefixMale = prefixPool.find(isMale);
    if (prefixMale) return prefixMale;

    const exactNonFemale = exactPool.find((v) => !isFemale(v));
    if (exactNonFemale) return exactNonFemale;

    const prefixNonFemale = prefixPool.find((v) => !isFemale(v));
    if (prefixNonFemale) return prefixNonFemale;

    if (exactPool.length > 0) return exactPool[0];
    if (prefixPool.length > 0) return prefixPool[0];

    if (targetPrefix === 'en') {
      return voices.find(isMale) || voices.find((v) => !isFemale(v)) || voices[0];
    }
    return null;
  }

  private normalizeDairyPhonetics(text: string): string {
    return text
      .replace(/\bmeaning\s*[yb]\b/gi, 'meaning of')
      .replace(
        /\b(my\s*statis|my\s*status|my\s*static|my\s*titis|mystatis|mystatus|mystatic|mass\s*status|mass\s*titis|masstatis|mastites|mustitis|must\s*titis|masteritis|master\s*status|master\s*this|mustard\s*is|mercedes|masturitis|masturitise|match\s*today|masturi\w*|masteri\w*|mastiti\w*|mastur\w*)\b/gi,
        'mastitis'
      )
      .replace(
        /\b(quad\s*master|quad\s*mast\s*test|quad\s*my\s*test|god\s*master|card\s*master|court\s*master|quad\s*test)\b/gi,
        'quadmastest'
      )
      .replace(/\b(in the form|the form|in form)\b/gi, 'in the farm')
      .replace(/\bform\b/gi, 'farm')
      .replace(/\b(capital|theatre|kettle|cattles)\b/gi, 'cattle')
      .replace(/\b(rahul|ravel|raghav|raghul)\b/gi, 'ragul')
      .replace(
        /\b(extra|is\s*trust|s\s*trust|east\s*rus|es\s*truss|s\s*trus|s\s*stress)\b/gi,
        'estrus'
      )
      .replace(/\b(sai\s*lage|cy\s*lage|sil\s*age)\b/gi, 'silage')
      .replace(/\b(father\s*grass|father\s*crop|further\s*grass)\b/gi, 'fodder grass');
  }

  private dispatchAccumulatedSpeech(): void {
    if (this.isDispatchingTurn) return;
    const finalQuery = this.accumulatedSpeech.trim();
    this.accumulatedSpeech = '';
    if (!finalQuery || finalQuery.length <= 1) return;

    const now = Date.now();
    const cleanFinal = finalQuery.toLowerCase().replace(/[^a-z0-9\u0B80-\u0BFF\u0900-\u097F]/g, '');
    const cleanLast = this.lastSentTranscript
      .toLowerCase()
      .replace(/[^a-z0-9\u0B80-\u0BFF\u0900-\u097F]/g, '');
    const isDuplicate = Boolean(
      cleanLast &&
        cleanFinal &&
        (cleanLast === cleanFinal ||
          (cleanLast.length > 5 &&
            cleanFinal.length > 5 &&
            (cleanLast.includes(cleanFinal) || cleanFinal.includes(cleanLast))))
    );

    if (isDuplicate && now - this.lastTranscriptTime < DUPLICATE_SUPPRESSION_MS) {
      return;
    }

    this.isDispatchingTurn = true;
    this.turnTranscriptDelivered = true;
    this.lastSentTranscript = finalQuery;
    this.lastTranscriptTime = now;

    try {
      this.onSilenceEndCallback?.();
      this.onTranscriptCallback?.(finalQuery, this.selectedLanguage);
    } finally {
      this.isDispatchingTurn = false;
    }
  }

  private initSpeechRecognition(): void {
    if (typeof window === 'undefined') return;
    const win = window as WindowWithAudioApis;
    const SpeechRecognitionCtor = win.SpeechRecognition || win.webkitSpeechRecognition;
    if (!SpeechRecognitionCtor) {
      console.info('[AudioController] SpeechRecognition API unavailable; using MediaRecorder upload.');
      return;
    }

    try {
      const recognition = new SpeechRecognitionCtor();
      recognition.continuous = true;
      recognition.interimResults = false;
      recognition.lang = mapLanguageToBcp47(this.selectedLanguage);

      recognition.onresult = (event: SpeechRecognitionEventLike) => {
        if (this.isDestroyed || !this.isListening) return;
        // When backend WebSocket is open, let backend STT handle multilingual transcription.
        if (this.socket && this.socket.readyState === WebSocket.OPEN) {
          return;
        }
        // In non-English auto/ta/hi modes, prefer MediaRecorder -> /api/chat/audio Whisper STT.
        if (this.selectedLanguage === 'auto') {
          return;
        }

        const lastResultIndex = event.results.length - 1;
        const lastResult = event.results[lastResultIndex];
        const rawTranscript = lastResult?.[0]?.transcript?.trim() ?? '';
        if (!rawTranscript) return;

        const transcript = this.normalizeDairyPhonetics(rawTranscript);
        const lower = transcript.toLowerCase();

        const ghostHallucinations = [
          'thank you for watching',
          'subtitles by',
          'amara.org',
          'english subtitles',
          'please subscribe',
        ];
        if (ghostHallucinations.some((g) => lower.includes(g))) {
          return;
        }

        const cleanChars = transcript.replace(/[^a-zA-Z0-9\u0B80-\u0BFF\u0900-\u097F]/g, '');
        if (cleanChars.length < 2) return;

        if (this.isSynthesizing) {
          if (!this.canAutoResumeListening()) {
            return;
          }
          const wordCount = transcript.split(/\s+/).length;
          if (wordCount >= 2 || transcript.length >= 6) {
            this.stopSpeaking();
            this.onInterruptionCallback?.();
            this.accumulatedSpeech = transcript;
          } else {
            return;
          }
        } else if (!this.accumulatedSpeech) {
          this.accumulatedSpeech = transcript;
        } else if (!this.accumulatedSpeech.toLowerCase().includes(lower)) {
          this.accumulatedSpeech += ` ${transcript}`;
        }

        if (this.speechDebounceTimer !== null) {
          clearTimeout(this.speechDebounceTimer);
        }
        this.speechDebounceTimer = setTimeout(() => {
          this.speechDebounceTimer = null;
          if (this.isDestroyed || !this.isListening) return;
          this.dispatchAccumulatedSpeech();
        }, SILENCE_ENDPOINT_MS);
      };

      recognition.onerror = (event: SpeechRecognitionErrorEventLike) => {
        if (event.error !== 'no-speech' && event.error !== 'aborted') {
          console.warn('[AudioController] Speech recognition notice:', event.error);
        }
      };

      recognition.onend = () => {
        if (this.recognitionRestartTimer !== null) {
          clearTimeout(this.recognitionRestartTimer);
          this.recognitionRestartTimer = null;
        }
        if (!this.isListening || !this.canAutoResumeListening()) {
          return;
        }
        this.recognitionRestartTimer = setTimeout(() => {
          this.recognitionRestartTimer = null;
          if (this.isListening && this.canAutoResumeListening() && this.recognition) {
            try {
              this.recognition.start();
            } catch {
              // Ignore InvalidStateError if already started.
            }
          }
        }, RECOGNITION_RESTART_DELAY_MS);
      };

      this.recognition = recognition;
    } catch (err) {
      console.warn('[AudioController] SpeechRecognition initialization notice:', err);
    }
  }

  private startMediaRecorder(stream: MediaStream): void {
    if (typeof MediaRecorder === 'undefined') {
      console.warn('[AudioController] MediaRecorder is not available in this browser.');
      return;
    }
    this.stopMediaRecorder(false);

    const { mimeType, ext } = pickRecorderMimeType();
    const localChunks: Blob[] = [];
    let shouldSubmit = false;
    this.turnTranscriptDelivered = false;
    this.speechDetectedInTurn = false;
    this.turnMaxRms = 0;
    this.turnMaxPeak = 0;

    try {
      const recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
      const effectiveMime = recorder.mimeType || mimeType || 'audio/webm';
      recorder.ondataavailable = (event: BlobEvent) => {
        if (event.data && event.data.size > 0) {
          localChunks.push(event.data);
        }
      };
      recorder.onstop = () => {
        const alreadyDelivered = this.turnTranscriptDelivered;
        const blob = new Blob(localChunks, { type: effectiveMime });
        console.log('[AudioController] MediaRecorder stopped:', {
          mimeType: effectiveMime,
          byteSize: blob.size,
          chunkCount: localChunks.length,
          submitRequested: shouldSubmit,
          transcriptAlreadyDelivered: alreadyDelivered,
          speechDetected: this.speechDetectedInTurn,
          maxRms: Number(this.turnMaxRms.toFixed(4)),
          maxPeak: Number(this.turnMaxPeak.toFixed(4)),
        });

        if (!shouldSubmit || alreadyDelivered || this.isDestroyed) {
          return;
        }
        if (blob.size >= MIN_AUDIO_BLOB_BYTES) {
          this.onAudioCapturedCallback?.(blob, `voice_turn.${ext}`);
        } else {
          this.onErrorCallback?.('No audio was captured. Please check your microphone and try again.');
        }
      };
      recorder.start(250);
      this.mediaRecorder = recorder;
      this.stopActiveRecorderFn = (submitAudio: boolean) => {
        shouldSubmit = submitAudio;
        if (recorder.state !== 'inactive') {
          try {
            recorder.stop();
          } catch {
            // Ignore recorder stop errors.
          }
        }
      };
      console.log('[AudioController] MediaRecorder started:', {
        mimeType: effectiveMime,
        ext,
        state: recorder.state,
      });
    } catch (err) {
      console.warn('[AudioController] Failed to start MediaRecorder:', err);
    }
  }

  private stopMediaRecorder(submitAudio: boolean): void {
    const stopFn = this.stopActiveRecorderFn;
    this.stopActiveRecorderFn = null;
    this.mediaRecorder = null;
    if (stopFn) {
      stopFn(submitAudio);
    }
  }

  private startLevelPolling(analyser: AnalyserNode): void {
    this.clearLevelPollTimer();
    const samples = new Float32Array(analyser.fftSize);

    this.levelPollTimer = setInterval(() => {
      if (!this.isListening || this.userManuallyMuted || this.isDestroyed) {
        return;
      }

      analyser.getFloatTimeDomainData(samples);
      let peak = 0;
      let sumSq = 0;
      for (let i = 0; i < samples.length; i++) {
        const abs = Math.abs(samples[i]);
        if (abs > peak) peak = abs;
        sumSq += samples[i] * samples[i];
      }
      const rms = Math.sqrt(sumSq / samples.length);
      if (rms > this.turnMaxRms) this.turnMaxRms = rms;
      if (peak > this.turnMaxPeak) this.turnMaxPeak = peak;

      this.onAudioLevelCallback?.(Math.min(1, Math.max(rms * 12, peak * 2.5)));

      if (this.isSynthesizing) {
        if (!this.canAutoResumeListening()) {
          this.voiceInterruptionFrames = 0;
          return;
        }
        if (Date.now() - this.speechStartTime > 400 && (rms > BARGE_IN_RMS || peak > 0.25)) {
          this.voiceInterruptionFrames += 1;
          if (this.voiceInterruptionFrames >= BARGE_IN_FRAMES) {
            this.voiceInterruptionFrames = 0;
            console.log('[AudioController] Hands-free barge-in detected:', { rms, peak });
            this.stopSpeaking();
            this.onInterruptionCallback?.();
          }
        } else {
          this.voiceInterruptionFrames = 0;
        }
        return;
      }

      // Independent AnalyserNode speech-onset + ~800ms silence endpointing
      // (works even when SpeechRecognition emits no interim transcript or ScriptProcessor stalls).
      const isSpeechFrame = rms >= SPEECH_ONSET_RMS || peak >= SPEECH_ONSET_PEAK;
      if (isSpeechFrame) {
        if (!this.speechDetectedInTurn) {
          console.log('[AudioController] Speech onset detected:', {
            rms: Number(rms.toFixed(4)),
            peak: Number(peak.toFixed(4)),
            voiceMode: this.voiceMode,
          });
        }
        this.speechDetectedInTurn = true;
        this.isSpeakingDetected = true;
        this.onVadStatusCallback?.('speech');
        if (this.handsfreeSilenceTimer !== null) {
          clearTimeout(this.handsfreeSilenceTimer);
          this.handsfreeSilenceTimer = null;
        }
      } else if (
        this.voiceMode === 'handsfree' &&
        this.speechDetectedInTurn &&
        this.handsfreeSilenceTimer === null
      ) {
        this.handsfreeSilenceTimer = setTimeout(() => {
          this.handsfreeSilenceTimer = null;
          if (
            this.isListening &&
            this.canAutoResumeListening() &&
            this.speechDetectedInTurn &&
            !this.turnTranscriptDelivered
          ) {
            console.log('[AudioController] Hands-free silence endpoint (~800ms); submitting audio.');
            this.stopStreaming({ userInitiated: false, submitAudio: true });
          }
        }, SILENCE_ENDPOINT_MS);
      }
    }, LEVEL_POLL_INTERVAL_MS);
  }

  public setCallbacks(callbacks: AudioControllerCallbacks): void {
    this.onInterruptionCallback = callbacks.onInterruption;
    this.onTranscriptCallback = callbacks.onTranscript;
    this.onAssistantResponseCallback = callbacks.onAssistantResponse;
    this.onAudioCapturedCallback = callbacks.onAudioCaptured ?? null;
    this.onAudioLevelCallback = callbacks.onAudioLevel ?? null;
    this.onClapWakeCallback = callbacks.onClapWake ?? null;
    this.onSilenceEndCallback = callbacks.onSilenceEnd ?? null;
    this.onSpeechEndCallback = callbacks.onSpeechEnd ?? null;
    this.onNoiseAlertCallback = callbacks.onNoiseAlert ?? null;
    this.onVadStatusCallback = callbacks.onVadStatus ?? null;
    this.onErrorCallback = callbacks.onError ?? null;
  }

  public async startStreaming(sessionId?: string, farmId?: string): Promise<void> {
    if (this.isDestroyed) {
      this.isDestroyed = false;
    }

    if (this.isSynthesizing) {
      this.stopSpeaking();
    }

    // Unlock AudioContext immediately on user gesture if already allocated.
    this.resumeAudioContext();

    this.userManuallyMuted = false;
    this.isListening = true;
    this.turnTranscriptDelivered = false;
    this.speechDetectedInTurn = false;

    try {
      if (this.socket && this.socket.readyState === WebSocket.OPEN && this.mediaStream) {
        if (this.audioContext && this.audioContext.state === 'suspended') {
          await this.audioContext.resume();
        }
        if (farmId) {
          this.socket.send(JSON.stringify({ type: 'set_farm', farm_id: farmId }));
        }
        this.startMediaRecorder(this.mediaStream);
        if (this.recognition && !this.isSynthesizing && this.selectedLanguage !== 'auto') {
          this.recognition.lang = mapLanguageToBcp47(this.selectedLanguage);
          try {
            this.recognition.start();
          } catch {
            // Ignore InvalidStateError if already active.
          }
        }
        return;
      }

      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });

      if (!this.isListening || this.userManuallyMuted || this.isDestroyed) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }

      this.mediaStream = stream;
      const track = stream.getAudioTracks()[0];
      const trackSettings = track?.getSettings?.();
      console.log('[AudioController] Mic ready:', {
        deviceId: trackSettings?.deviceId ?? 'unknown',
        label: track?.label ?? 'unknown',
        muted: track?.muted ?? false,
        readyState: track?.readyState ?? 'unknown',
        voiceMode: this.voiceMode,
        language: this.selectedLanguage,
        recognitionLang: this.recognition?.lang,
      });

      const win = window as WindowWithAudioApis;
      const AudioCtx = win.AudioContext || win.webkitAudioContext;
      if (!AudioCtx) {
        throw new Error('AudioContext is not supported in this browser.');
      }

      // Use native hardware sample rate so Windows 48 kHz mics never stall AudioContext/AnalyserNode.
      const audioContext = new AudioCtx();
      if (audioContext.state === 'suspended') {
        await audioContext.resume();
      }
      const sourceNode = audioContext.createMediaStreamSource(stream);
      const processorNode = audioContext.createScriptProcessor(4096, 1, 1);
      const analyserNode = audioContext.createAnalyser();
      analyserNode.fftSize = 1024;

      this.audioContext = audioContext;
      this.sourceNode = sourceNode;
      this.processorNode = processorNode;
      this.analyserNode = analyserNode;

      this.startMediaRecorder(stream);
      this.startLevelPolling(analyserNode);

      if (this.socket) {
        try {
          this.socket.close();
        } catch {
          // Ignore close errors on stale sockets.
        }
      }

      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const host = window.location.host;
      const queryParam = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : '';
      const wsUrl = `${protocol}//${host}/ws/audio${queryParam}`;

      const socket = new WebSocket(wsUrl);
      socket.binaryType = 'arraybuffer';
      this.socket = socket;

      socket.onopen = () => {
        console.log('[AudioController] WebSocket connected:', wsUrl, 'farmId:', farmId);
        if (farmId && socket.readyState === WebSocket.OPEN) {
          socket.send(JSON.stringify({ type: 'set_farm', farm_id: farmId }));
        }
      };

      socket.onerror = (event) => {
        console.warn('[AudioController] WebSocket notice (MediaRecorder fallback active):', event);
      };

      socket.onclose = () => {
        this.isSpeakingDetected = false;
        this.onVadStatusCallback?.('idle');
      };

      socket.onmessage = (event: MessageEvent) => {
        if (typeof event.data !== 'string') return;
        try {
          const data = JSON.parse(event.data) as WsServerMessage;

          if (data.type === 'error') {
            console.warn('[AudioController] WS error message:', data.code, data.message);
            if (data.code === 'FARM_ID_REQUIRED' || data.code === 'FARM_MISMATCH') {
              this.onErrorCallback?.(data.message || 'Voice session farm association failed.');
            }
          } else if (data.type === 'vad_status') {
            this.isSpeakingDetected = data.status === 'speech';
            if (data.status) {
              this.onVadStatusCallback?.(data.status);
            }
          } else if (data.type === 'interrupt') {
            if (
              this.isSynthesizing &&
              this.canAutoResumeListening() &&
              Date.now() - this.speechStartTime > 300
            ) {
              this.stopSpeaking();
              this.onInterruptionCallback?.();
            }
          } else if (data.type === 'user_transcript') {
            if (!this.isListening || this.userManuallyMuted) return;
            const text = (data.text ?? '').trim();
            const now = Date.now();
            if (
              text &&
              (text.toLowerCase() !== this.lastSentTranscript.toLowerCase() ||
                now - this.lastTranscriptTime > 2500)
            ) {
              this.turnTranscriptDelivered = true;
              this.lastSentTranscript = text;
              this.lastTranscriptTime = now;
              this.onTranscriptCallback?.(text, data.language || this.selectedLanguage);
            }
          } else if (data.type === 'agent_response') {
            const responseText = (data.response_text ?? data.text ?? '').trim();
            if (responseText) {
              this.onAssistantResponseCallback?.(responseText, data.tool_meta ?? null);
            }
          }
        } catch (err) {
          console.error('[AudioController] Error parsing WS message:', err);
        }
      };

      processorNode.onaudioprocess = (event: AudioProcessingEvent) => {
        const outputData = event.outputBuffer.getChannelData(0);
        outputData.fill(0);

        if (!this.isListening || this.userManuallyMuted || this.isDestroyed) {
          return;
        }

        const inputData = event.inputBuffer.getChannelData(0);
        let maxVal = 0;
        let sumSq = 0;
        for (let i = 0; i < inputData.length; i++) {
          const abs = Math.abs(inputData[i]);
          if (abs > maxVal) maxVal = abs;
          sumSq += inputData[i] * inputData[i];
        }
        const rms = Math.sqrt(sumSq / inputData.length);
        const now = Date.now();

        if (rms > 0.45 && !this.isSynthesizing) {
          this.highNoiseCounter++;
          if (this.highNoiseCounter > 30 && now - this.lastNoiseAlertTime > 15000) {
            this.lastNoiseAlertTime = now;
            this.highNoiseCounter = 0;
            this.onNoiseAlertCallback?.(
              'High background noise detected. Please speak closer to the microphone.'
            );
          }
        } else {
          this.highNoiseCounter = Math.max(0, this.highNoiseCounter - 1);
        }

        // Clap wake-up strictly gated to hands-free mode.
        if (this.canAutoResumeListening() && maxVal > 0.9 && maxVal / (rms + 0.001) > 3.5) {
          if (now - this.lastClapTime > 2000) {
            this.lastClapTime = now;
            this.onClapWakeCallback?.();
          }
        }

        if (this.isSynthesizing) {
          return;
        }

        if (!this.socket || this.socket.readyState !== WebSocket.OPEN) return;
        if (rms < WS_NOISE_GATE_RMS && !this.isSpeakingDetected) {
          return;
        }

        const pcm16 = new Int16Array(inputData.length);
        for (let i = 0; i < inputData.length; i++) {
          const sample = Math.max(-1, Math.min(1, inputData[i]));
          pcm16[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
        }
        this.socket.send(pcm16.buffer);
      };

      sourceNode.connect(analyserNode);
      sourceNode.connect(processorNode);
      processorNode.connect(audioContext.destination);

      if (audioContext.state === 'suspended') {
        await audioContext.resume();
      }
      console.log('[AudioController] AudioContext ready:', {
        state: audioContext.state,
        sampleRate: audioContext.sampleRate,
      });

      if (this.recognition && !this.isSynthesizing && this.selectedLanguage !== 'auto') {
        this.recognition.lang = mapLanguageToBcp47(this.selectedLanguage);
        try {
          this.recognition.start();
        } catch {
          // Ignore InvalidStateError if already started.
        }
      }
    } catch (err) {
      this.isListening = false;
      this.stopStreaming({ userInitiated: true, submitAudio: false });
      console.error('[AudioController] Failed to access microphone:', err);
      throw err;
    }
  }

  public stopStreaming(options?: { userInitiated?: boolean; submitAudio?: boolean }): void {
    const userInitiated = options?.userInitiated ?? true;
    const submitAudio = options?.submitAudio ?? false;

    this.isListening = false;
    this.isSpeakingDetected = false;
    this.accumulatedSpeech = '';
    this.voiceInterruptionFrames = 0;
    this.highNoiseCounter = 0;

    if (userInitiated) {
      this.userManuallyMuted = true;
    }

    if (this.speechDebounceTimer !== null) {
      clearTimeout(this.speechDebounceTimer);
      this.speechDebounceTimer = null;
    }
    if (this.handsfreeSilenceTimer !== null) {
      clearTimeout(this.handsfreeSilenceTimer);
      this.handsfreeSilenceTimer = null;
    }
    if (this.recognitionRestartTimer !== null) {
      clearTimeout(this.recognitionRestartTimer);
      this.recognitionRestartTimer = null;
    }

    this.clearLevelPollTimer();

    // Stop MediaRecorder BEFORE stopping MediaStream tracks so final blob flushes cleanly.
    this.stopMediaRecorder(submitAudio);

    if (this.recognition) {
      try {
        this.recognition.abort();
      } catch {
        // Ignore abort errors when recognition is idle.
      }
    }

    if (this.sourceNode) {
      try {
        this.sourceNode.disconnect();
      } catch {
        // Ignore disconnect errors.
      }
      this.sourceNode = null;
    }

    if (this.processorNode) {
      this.processorNode.onaudioprocess = null;
      try {
        this.processorNode.disconnect();
      } catch {
        // Ignore disconnect errors.
      }
      this.processorNode = null;
    }

    if (this.analyserNode) {
      try {
        this.analyserNode.disconnect();
      } catch {
        // Ignore disconnect errors.
      }
      this.analyserNode = null;
    }

    if (this.mediaStream) {
      this.mediaStream.getTracks().forEach((track) => {
        try {
          track.stop();
        } catch {
          // Ignore track stop errors.
        }
      });
      this.mediaStream = null;
    }

    if (this.audioContext) {
      try {
        void this.audioContext.close().catch(() => {});
      } catch {
        // Ignore close errors.
      }
      this.audioContext = null;
    }

    if (this.socket) {
      const ws = this.socket;
      this.socket = null;
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      try {
        if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) {
          ws.close(1000, 'Stopped streaming');
        }
      } catch {
        // Ignore socket close errors.
      }
    }

    this.onAudioLevelCallback?.(0);
    this.onVadStatusCallback?.('idle');
  }

  public stopSpeaking(): void {
    this.playbackToken += 1;
    this.clearKeepAliveTimer();
    if (this.postSpeechTimer !== null) {
      clearTimeout(this.postSpeechTimer);
      this.postSpeechTimer = null;
    }
    if (this.voiceLoadFallbackTimer !== null) {
      clearTimeout(this.voiceLoadFallbackTimer);
      this.voiceLoadFallbackTimer = null;
    }
    this.cleanupAudioElement();
    if (this.activeUtterance) {
      this.activeUtterance.onend = null;
      this.activeUtterance.onerror = null;
      this.activeUtterance = null;
    }
    if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
      window.speechSynthesis.cancel();
    }
    this.suppressAutoResumeForCurrentPlayback = false;
    this.isSynthesizing = false;
  }

  private finalizeSpeechPlayback(canceled: boolean): void {
    this.clearKeepAliveTimer();
    this.cleanupAudioElement();
    this.activeUtterance = null;
    if (this.postSpeechTimer !== null) {
      clearTimeout(this.postSpeechTimer);
      this.postSpeechTimer = null;
    }

    if (canceled) {
      this.suppressAutoResumeForCurrentPlayback = false;
      this.isSynthesizing = false;
      return;
    }

    const suppressAutoResume = this.suppressAutoResumeForCurrentPlayback;
    this.suppressAutoResumeForCurrentPlayback = false;

    this.postSpeechTimer = setTimeout(() => {
      this.postSpeechTimer = null;
      this.isSynthesizing = false;
      if (this.isDestroyed) return;

      const shouldAutoResume = !suppressAutoResume && this.canAutoResumeListening();
      this.onSpeechEndCallback?.(shouldAutoResume);

      if (shouldAutoResume && this.isListening && this.recognition && this.selectedLanguage !== 'auto') {
        try {
          this.recognition.start();
        } catch {
          // Ignore InvalidStateError if already active.
        }
      }
    }, POST_SPEECH_GRACE_MS);
  }

  /**
   * Fetches backend `/api/tts` MP3 with `cache: 'no-store'` (falling back to `POST /api/tts`
   * when the GET URL is long or fails), logs exact response headers and any `<audio>` error,
   * and only falls back to browser SpeechSynthesis if backend MP3 synthesis fails.
   */
  public playAudioResponse(
    audioUrl: string | null | undefined,
    fallbackText: string,
    detectedLanguage?: string,
    options?: { suppressAutoResume?: boolean }
  ): void {
    const targetLang = detectedLanguage || this.selectedLanguage || 'en';
    const bcp47 = mapLanguageToBcp47(targetLang);
    const suppressAutoResume = Boolean(options?.suppressAutoResume);

    if (typeof Audio === 'undefined') {
      console.warn('[AudioController] Audio API unavailable; falling back to SpeechSynthesis:', bcp47);
      this.speakText(fallbackText, bcp47, { suppressAutoResume });
      return;
    }

    this.stopSpeaking();
    const token = this.playbackToken;
    this.suppressAutoResumeForCurrentPlayback = suppressAutoResume;
    this.isSynthesizing = true;
    this.speechStartTime = Date.now();

    const resolvedUrl = audioUrl ? normalizeAudioUrl(audioUrl) : '';
    const bustUrl = resolvedUrl
      ? `${resolvedUrl}${resolvedUrl.includes('?') ? '&' : '?'}ts=${Date.now()}`
      : '';

    const fetchMp3 = async (): Promise<{ blob: Blob; sourceUrl: string }> => {
      if (bustUrl && bustUrl.length <= MAX_GET_TTS_URL_LENGTH) {
        const res = await fetch(bustUrl, { cache: 'no-store' });
        console.info('[AudioController] GET /api/tts response:', {
          url: bustUrl,
          status: res.status,
          contentType: res.headers.get('content-type'),
          cacheControl: res.headers.get('cache-control'),
          provider: res.headers.get('x-tts-provider'),
          voice: res.headers.get('x-tts-voice'),
          language: res.headers.get('x-tts-language'),
          fallback: res.headers.get('x-tts-fallback'),
        });
        if (res.ok) {
          return { blob: await res.blob(), sourceUrl: bustUrl };
        }
        console.warn('[AudioController] GET /api/tts non-OK; retrying via POST /api/tts:', res.status);
      }

      const postRes = await fetch('/api/tts', {
        method: 'POST',
        cache: 'no-store',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          text: fallbackText,
          language: targetLang,
        }),
      });
      console.info('[AudioController] POST /api/tts response:', {
        url: '/api/tts',
        status: postRes.status,
        contentType: postRes.headers.get('content-type'),
        cacheControl: postRes.headers.get('cache-control'),
        provider: postRes.headers.get('x-tts-provider'),
        voice: postRes.headers.get('x-tts-voice'),
        language: postRes.headers.get('x-tts-language'),
        fallback: postRes.headers.get('x-tts-fallback'),
      });
      if (!postRes.ok) {
        throw new Error(`POST /api/tts failed with HTTP ${postRes.status}`);
      }
      return { blob: await postRes.blob(), sourceUrl: '/api/tts' };
    };

    void fetchMp3()
      .then(({ blob, sourceUrl }) => {
        if (token !== this.playbackToken || this.isDestroyed) {
          return;
        }
        const objectUrl = URL.createObjectURL(blob);
        this.activeObjectUrl = objectUrl;
        const audio = new Audio(objectUrl);
        this.activeAudioElement = audio;

        audio.onended = () => {
          this.finalizeSpeechPlayback(false);
        };

        audio.onpause = () => {
          if (this.activeAudioElement === audio && audio.currentTime > 0 && audio.ended) {
            this.finalizeSpeechPlayback(false);
          }
        };

        audio.onerror = () => {
          const mediaErr = audio.error;
          console.warn('[AudioController] <audio> playback error; falling back to SpeechSynthesis:', {
            sourceUrl,
            byteSize: blob.size,
            mimeType: blob.type,
            lang: bcp47,
            code: mediaErr?.code ?? null,
            message: mediaErr?.message || 'Unknown media error',
          });
          this.cleanupAudioElement();
          this.isSynthesizing = false;
          this.speakText(fallbackText, bcp47, { suppressAutoResume });
        };

        audio.play().catch((err: unknown) => {
          console.warn('[AudioController] audio.play() rejected; falling back to SpeechSynthesis:', {
            sourceUrl,
            byteSize: blob.size,
            mimeType: blob.type,
            lang: bcp47,
            error: err instanceof Error ? err.message : String(err),
          });
          this.cleanupAudioElement();
          this.isSynthesizing = false;
          this.speakText(fallbackText, bcp47, { suppressAutoResume });
        });
      })
      .catch((err: unknown) => {
        if (token !== this.playbackToken || this.isDestroyed) {
          return;
        }
        console.warn('[AudioController] Backend TTS fetch failed; falling back to SpeechSynthesis:', {
          audioUrl: bustUrl || resolvedUrl,
          lang: bcp47,
          error: err instanceof Error ? err.message : String(err),
        });
        this.isSynthesizing = false;
        this.speakText(fallbackText, bcp47, { suppressAutoResume });
      });
  }

  public speakText(
    text: string,
    lang = 'en-IN',
    options?: { suppressAutoResume?: boolean }
  ): void {
    const suppressAutoResume = Boolean(options?.suppressAutoResume);
    if (typeof window === 'undefined' || !('speechSynthesis' in window)) {
      this.isSynthesizing = false;
      this.onSpeechEndCallback?.(!suppressAutoResume && this.canAutoResumeListening());
      return;
    }

    this.stopSpeaking();
    this.suppressAutoResumeForCurrentPlayback = suppressAutoResume;
    this.isSynthesizing = true;

    if (this.socket && this.socket.readyState === WebSocket.OPEN) {
      try {
        this.socket.send(JSON.stringify({ type: 'reset_vad' }));
      } catch {
        // Ignore send errors.
      }
    }

    const cleanText = this.cleanTextForSpeech(text);
    if (!cleanText) {
      this.suppressAutoResumeForCurrentPlayback = false;
      this.isSynthesizing = false;
      this.onSpeechEndCallback?.(!suppressAutoResume && this.canAutoResumeListening());
      return;
    }

    if (
      !suppressAutoResume &&
      this.recognition &&
      this.isListening &&
      this.canAutoResumeListening() &&
      this.selectedLanguage !== 'auto'
    ) {
      try {
        this.recognition.start();
      } catch {
        // Ignore InvalidStateError if already active.
      }
    }

    const doSpeak = () => {
      if (!this.isSynthesizing || this.isDestroyed) return;
      this.speechStartTime = Date.now();
      const utterance = new SpeechSynthesisUtterance(cleanText);
      this.activeUtterance = utterance;
      utterance.lang = lang;

      const matchedVoice = this.pickVoiceForLanguage(lang);
      if (matchedVoice) {
        utterance.voice = matchedVoice;
        console.info('[AudioController] SpeechSynthesis fallback voice:', matchedVoice.name, matchedVoice.lang);
      } else {
        console.warn('[AudioController] No matching male/locale SpeechSynthesis voice for:', lang);
      }
      utterance.volume = 1.0;
      utterance.rate = 1.0;

      this.clearKeepAliveTimer();
      this.speechKeepAliveTimer = setInterval(() => {
        if (!('speechSynthesis' in window) || !window.speechSynthesis.speaking) {
          this.clearKeepAliveTimer();
        } else {
          window.speechSynthesis.pause();
          window.speechSynthesis.resume();
        }
      }, KEEP_ALIVE_INTERVAL_MS);

      utterance.onend = () => {
        this.finalizeSpeechPlayback(false);
      };

      utterance.onerror = (event: SpeechSynthesisErrorEventLike) => {
        const canceled = event.error === 'canceled' || event.error === 'interrupted';
        this.finalizeSpeechPlayback(canceled);
      };

      window.speechSynthesis.speak(utterance);
    };

    if (this.cachedVoices.length === 0 && window.speechSynthesis.getVoices().length === 0) {
      const onLoaded = () => {
        this.cachedVoices = window.speechSynthesis.getVoices();
        if (this.voiceLoadFallbackTimer !== null) {
          clearTimeout(this.voiceLoadFallbackTimer);
          this.voiceLoadFallbackTimer = null;
        }
        window.speechSynthesis.onvoiceschanged = this.voicesChangedHandler;
        doSpeak();
      };
      window.speechSynthesis.onvoiceschanged = onLoaded;
      this.voiceLoadFallbackTimer = setTimeout(() => {
        this.voiceLoadFallbackTimer = null;
        if (this.isSynthesizing && !this.isDestroyed) {
          doSpeak();
        }
      }, VOICE_LOAD_FALLBACK_MS);
    } else {
      doSpeak();
    }
  }

  public destroy(): void {
    this.isDestroyed = true;
    this.clearAutoTimers();
    this.stopSpeaking();
    this.stopStreaming({ userInitiated: true, submitAudio: false });
    if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
      window.speechSynthesis.onvoiceschanged = null;
    }
    this.voicesChangedHandler = null;
    this.onInterruptionCallback = null;
    this.onTranscriptCallback = null;
    this.onAssistantResponseCallback = null;
    this.onAudioCapturedCallback = null;
    this.onAudioLevelCallback = null;
    this.onClapWakeCallback = null;
    this.onSilenceEndCallback = null;
    this.onSpeechEndCallback = null;
    this.onNoiseAlertCallback = null;
    this.onVadStatusCallback = null;
    this.onErrorCallback = null;
  }
}

export const audioController = new AudioController();
