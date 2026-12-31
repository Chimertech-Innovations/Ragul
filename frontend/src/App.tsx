import React, { useState, useEffect, useRef } from 'react';
import { Header } from './components/Header';
import { TalkingRagul3D } from './components/TalkingRagul3D';
import { ConversationFeed } from './components/ConversationFeed';
import { FarmTelemetryPanel } from './components/FarmTelemetryPanel';
import { LeftDiagramPanel } from './components/LeftDiagramPanel';
import { useRagulStore, ChatMessageItem, SpeechLanguage, VoiceMode } from './store/useRagulStore';
import { audioController } from './services/audioEngine';
import { Send, Mic, MicOff, X, MessageSquare, Activity, BarChart3, Radio } from 'lucide-react';

export const App: React.FC = () => {
  const [inputValue, setInputValue] = useState('');
  const [theme, setTheme] = useState<'dark' | 'light'>(() => {
    return (localStorage.getItem('ragul_theme') as 'dark' | 'light') || 'dark';
  });
  const [isSideChatOpen, setIsSideChatOpen] = useState(false);
  const [isLeftDiagramOpen, setIsLeftDiagramOpen] = useState(false);
  const [activeDiagramMessage, setActiveDiagramMessage] = useState<ChatMessageItem | null>(null);
  const [activeSideTab, setActiveSideTab] = useState<'chat' | 'telemetry'>('chat');

  const {
    sessionId,
    setSessionId,
    farmId,
    voiceMode,
    setVoiceMode,
    selectedLanguage,
    setSelectedLanguage,
    audioLevel,
    setAudioLevel,
    isListening,
    setListening,
    isSpeaking,
    setSpeaking,
    setPlayingMessageId,
    setVadStatus,
    isProcessing,
    setProcessing,
    addMessage,
    triggerInterruption,
    messages
  } = useRagulStore();

  // Apply Theme to Document root
  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('ragul_theme', theme);
  }, [theme]);

  const toggleTheme = () => {
    setTheme(prev => (prev === 'dark' ? 'light' : 'dark'));
  };

  const handleSendMessageRef = useRef<(text?: string) => Promise<void>>(async () => {});
  const activeAbortControllerRef = useRef<AbortController | null>(null);
  const fetchTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastSentMessageRef = useRef<{ text: string; time: number }>({ text: '', time: 0 });
  const voiceModeRef = useRef<VoiceMode>(voiceMode);
  const selectedLanguageRef = useRef<SpeechLanguage>(selectedLanguage);
  const userManuallyMutedRef = useRef<boolean>(true);
  const sessionIdRef = useRef<string>(sessionId);
  const farmIdRef = useRef<string>(farmId);
  const isListeningRef = useRef<boolean>(isListening);
  const isSpeakingRef = useRef<boolean>(isSpeaking);

  voiceModeRef.current = voiceMode;
  selectedLanguageRef.current = selectedLanguage;
  sessionIdRef.current = sessionId;
  farmIdRef.current = farmId;
  isListeningRef.current = isListening;
  isSpeakingRef.current = isSpeaking;

  useEffect(() => {
    audioController.setVoiceMode(voiceMode);
    if (voiceMode === 'manual') {
      userManuallyMutedRef.current = true;
      setListening(false);
    }
  }, [voiceMode, setListening]);

  useEffect(() => {
    audioController.setLanguage(selectedLanguage);
  }, [selectedLanguage]);

  const handleSendMessage = async (textToSend?: string) => {
    const rawMessage = (textToSend || inputValue).trim();
    if (!rawMessage) return;

    const normalizedMsg = rawMessage.toLowerCase().replace(/[^a-z0-9]/g, '');
    const now = Date.now();
    const lastNormalized = lastSentMessageRef.current.text.toLowerCase().replace(/[^a-z0-9]/g, '');
    const timeSinceLast = now - lastSentMessageRef.current.time;

    // Strict Duplicate Suppression:
    // If the exact same question or a subset/extension was dispatched within the last 5 seconds, ignore duplicate!
    if (
      lastNormalized &&
      (lastNormalized === normalizedMsg || 
       (lastNormalized.length > 5 && normalizedMsg.length > 5 && (lastNormalized.includes(normalizedMsg) || normalizedMsg.includes(lastNormalized)))) &&
      timeSinceLast < 5000
    ) {
      console.log('[App] Suppressed duplicate question dispatch:', rawMessage);
      if (!textToSend) setInputValue('');
      return;
    }

    lastSentMessageRef.current = { text: rawMessage, time: now };

    const isFarmStatusQuery = (text: string): boolean => {
      if (!text) return false;
      const lower = text.toLowerCase().trim();
      const statusPhrases = [
        'today status', "today's status", 'what is today status', "what's today status",
        'what today status', 'today farm status', 'status today', 'farm status',
        'yesterday status', "yesterday's status", 'what is yesterday status', "what's yesterday status",
        'what yesterday status', 'yesterday farm status', 'status yesterday',
        'today summary', 'yesterday summary', 'what happened today', 'what happened yesterday',
        'what happned', 'what hapned', 'happned', 'hapned', 'happened',
        'stausts', 'stiats', 'stauts', 'current status', 'overall status',
        'today stausts', 'today stiats', 'what is today stausts', 'what is today stiats',
        'yesterday stausts', 'yesterday stiats', 'what is yesterday stausts', 'what is yesterday stiats',
        'farm activity', 'yesterday activity', 'today activity', 'yesterday data', 'today data',
        'இன்றைய பண்ணை நிலவரம்', 'இன்றைய நிலவரம்', 'நேற்றைய பண்ணை நிலவரம்', 'நேற்றைய நிலவரம்', 'பண்ணை நிலவரம்', 'நிலவரம்',
        'आज का स्टेटस', 'कल का स्टेटस', 'आज की स्थिति', 'कल की स्थिति', 'फार्म स्टेटस'
      ];
      if (statusPhrases.some(p => lower.includes(p))) return true;
      if (lower.includes('status') || lower.includes('stausts') || lower.includes('stiats') || lower.includes('stauts') || lower.includes('happ') || lower.includes('activit')) {
        if (lower.includes('today') || lower.includes('yesterday') || lower.includes('yester') || lower.includes('farm') || lower.includes('herd') || lower.length < 25) {
          return true;
        }
      }
      return false;
    };

    // Instant Barge-In / Interruption:
    // When user speaks a new question, cancel previous speech and abort previous backend request!
    if (activeAbortControllerRef.current) {
      console.log('[App] Aborting previous in-flight request for new question:', rawMessage);
      activeAbortControllerRef.current.abort();
      activeAbortControllerRef.current = null;
    }

    audioController.stopSpeaking();
    setSpeaking(false);
    setPlayingMessageId(null);
    triggerInterruption();

    addMessage({ role: 'user', content: rawMessage });
    if (!textToSend) setInputValue('');
    setProcessing(true);

    const controller = new AbortController();
    activeAbortControllerRef.current = controller;
    if (fetchTimeoutRef.current !== null) {
      clearTimeout(fetchTimeoutRef.current);
    }
    const timeoutId = setTimeout(() => controller.abort(), 25000);
    fetchTimeoutRef.current = timeoutId;

    try {
      const response = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: controller.signal,
        body: JSON.stringify({
          message: rawMessage,
          language: selectedLanguageRef.current,
          session_id: sessionId,
          farm_id: farmId
        })
      });
      clearTimeout(timeoutId);
      if (fetchTimeoutRef.current === timeoutId) {
        fetchTimeoutRef.current = null;
      }

      // If aborted by a subsequent question, drop quietly
      if (controller.signal.aborted) return;

      if (response.ok) {
        const data = await response.json();
        if (controller.signal.aborted) return;

        setProcessing(false);
        if (data.session_id && data.session_id !== sessionId) {
          setSessionId(data.session_id);
        }

        const msgId = `msg_${Date.now()}`;
        const replyLang = data.detected_language || selectedLanguageRef.current;
        const newAssistantMsg: ChatMessageItem = {
          id: msgId,
          role: 'assistant',
          content: data.response,
          audioUrl: data.audio_url || undefined,
          speechText: data.speech_text || undefined,
          language: replyLang,
          tool_meta: data.tool_meta,
          proof_images: data.proof_images || data.tool_meta?.proof_images || [],
          timestamp: new Date().toISOString()
        };

        addMessage(newAssistantMsg);

        // Automatically activate Left Diagram Panel when user asks for farm status
        const isStatusQuery = isFarmStatusQuery(rawMessage) || Boolean(data.tool_meta?.is_status_query);
        if (isStatusQuery) {
          setIsLeftDiagramOpen(true);
          setActiveDiagramMessage(newAssistantMsg);
        }

        // Play backend /api/tts MP3 (fallback to language-matched SpeechSynthesis, never locked to en-US)
        setPlayingMessageId(msgId);
        setSpeaking(true);
        audioController.playAudioResponse(
          data.audio_url,
          data.speech_text || data.response,
          replyLang
        );
      } else {
        setProcessing(false);
        let detail = `HTTP ${response.status}`;
        try {
          const errBody = await response.json();
          if (errBody?.detail) detail = String(errBody.detail);
        } catch {
          // Keep status text.
        }
        addMessage({
          role: 'assistant',
          content: `Error communicating with farm backend (${detail}). Please check server status.`
        });
      }
    } catch (e: unknown) {
      clearTimeout(timeoutId);
      if (fetchTimeoutRef.current === timeoutId) {
        fetchTimeoutRef.current = null;
      }
      if (controller.signal.aborted) {
        console.log('[App] In-flight request successfully cancelled for second question.');
        return;
      }
      setProcessing(false);
      console.error('Chat error:', e);
      const isTimeout = e instanceof Error && e.name === 'AbortError';
      addMessage({
        role: 'assistant',
        content: isTimeout
          ? 'Response took longer than expected (>25 seconds). Please try again or ask your question directly.'
          : 'Backend offline. Please ensure the FastAPI server is active.'
      });
    } finally {
      if (activeAbortControllerRef.current === controller) {
        activeAbortControllerRef.current = null;
      }
    }
  };

  handleSendMessageRef.current = handleSendMessage;

  const handleSendAudioBlobRef = useRef<(blob: Blob, filename: string) => Promise<void>>(async () => {});

  const handleSendAudioBlob = async (blob: Blob, filename: string) => {
    if (activeAbortControllerRef.current) {
      activeAbortControllerRef.current.abort();
      activeAbortControllerRef.current = null;
    }
    audioController.stopSpeaking();
    setSpeaking(false);
    setProcessing(true);

    const controller = new AbortController();
    activeAbortControllerRef.current = controller;
    if (fetchTimeoutRef.current !== null) {
      clearTimeout(fetchTimeoutRef.current);
    }
    const timeoutId = setTimeout(() => controller.abort(), 30000);
    fetchTimeoutRef.current = timeoutId;

    const formData = new FormData();
    formData.append('file', blob, filename);
    formData.append('session_id', sessionIdRef.current);
    formData.append('farm_id', farmIdRef.current);
    formData.append('language', selectedLanguageRef.current);

    try {
      const response = await fetch('/api/chat/audio', {
        method: 'POST',
        signal: controller.signal,
        body: formData
      });
      clearTimeout(timeoutId);
      if (fetchTimeoutRef.current === timeoutId) {
        fetchTimeoutRef.current = null;
      }
      if (controller.signal.aborted) return;

      if (!response.ok) {
        let detail = `HTTP ${response.status}`;
        try {
          const errBody = await response.json();
          if (errBody?.detail) detail = String(errBody.detail);
        } catch {
          // Keep HTTP status detail.
        }
        setProcessing(false);
        addMessage({
          role: 'assistant',
          content: `Voice request failed (${detail}). Please try speaking again or type your question.`
        });
        return;
      }

      const data = await response.json();
      if (controller.signal.aborted) return;
      setProcessing(false);

      if (data.status === 'no_speech_detected' || !data.transcript) {
        addMessage({
          role: 'assistant',
          content:
            data.response ||
            'Could not detect clear speech in the recording. Please speak closer to the microphone and try again.'
        });
        return;
      }

      if (data.session_id && data.session_id !== sessionIdRef.current) {
        setSessionId(data.session_id);
      }

      const msgId = `msg_${Date.now()}`;
      const replyLang = data.detected_language || selectedLanguageRef.current;
      addMessage({ role: 'user', content: data.transcript });
      addMessage({
        id: msgId,
        role: 'assistant',
        content: data.response,
        audioUrl: data.audio_url || undefined,
        speechText: data.speech_text || undefined,
        language: replyLang,
        tool_meta: data.tool_meta,
        proof_images: data.proof_images || data.tool_meta?.proof_images || []
      });

      setPlayingMessageId(msgId);
      setSpeaking(true);
      audioController.playAudioResponse(
        data.audio_url,
        data.speech_text || data.response,
        replyLang
      );
    } catch (err: unknown) {
      clearTimeout(timeoutId);
      if (fetchTimeoutRef.current === timeoutId) {
        fetchTimeoutRef.current = null;
      }
      if (controller.signal.aborted) return;
      setProcessing(false);
      console.error('[App] Audio upload error:', err);
      const isTimeout = err instanceof Error && err.name === 'AbortError';
      addMessage({
        role: 'assistant',
        content: isTimeout
          ? 'Voice transcription timed out. Please try again.'
          : 'Could not upload audio to the backend. Please check server status.'
      });
    } finally {
      if (activeAbortControllerRef.current === controller) {
        activeAbortControllerRef.current = null;
      }
    }
  };

  handleSendAudioBlobRef.current = handleSendAudioBlob;

  useEffect(() => {
    audioController.setCallbacks({
      onInterruption: () => {
        triggerInterruption();
        setSpeaking(false);
        setPlayingMessageId(null);
        if (activeAbortControllerRef.current) {
          activeAbortControllerRef.current.abort();
          activeAbortControllerRef.current = null;
        }
      },
      onTranscript: (text) => {
        if (text && text.trim()) {
          void handleSendMessageRef.current(text.trim());
        }
      },
      onAudioCaptured: (blob, filename) => {
        void handleSendAudioBlobRef.current(blob, filename);
      },
      onAudioLevel: (level) => {
        setAudioLevel(level);
      },
      onAssistantResponse: (text, toolMeta) => {
        setProcessing(false);
        const proofImages = Array.isArray(toolMeta?.proof_images)
          ? (toolMeta.proof_images as ChatMessageItem['proof_images'])
          : [];
        addMessage({
          role: 'assistant',
          content: text,
          tool_meta: toolMeta,
          proof_images: proofImages
        });
      },
      onVadStatus: (status) => {
        setVadStatus(status);
      },
      onError: (message) => {
        addMessage({ role: 'assistant', content: message });
      },
      onSilenceEnd: () => {
        console.log('[App] User speech query received. Querying backend...');
      },
      onSpeechEnd: (shouldAutoResume) => {
        setSpeaking(false);
        setPlayingMessageId(null);
        const allowResume =
          shouldAutoResume &&
          voiceModeRef.current === 'handsfree' &&
          !userManuallyMutedRef.current;

        if (!allowResume) {
          setListening(false);
          return;
        }

        audioController
          .startStreaming(sessionIdRef.current, farmIdRef.current)
          .then(() => {
            if (voiceModeRef.current === 'handsfree' && !userManuallyMutedRef.current) {
              setListening(true);
            } else {
              audioController.stopStreaming({ userInitiated: true, submitAudio: false });
              setListening(false);
            }
          })
          .catch((err) => {
            console.warn('[App] Hands-free mic resume notice:', err);
            setListening(false);
          });
      },
      onNoiseAlert: (msg) => {
        console.warn(`[App] Ambient audio notice: ${msg}`);
      },
      onClapWake: () => {
        if (
          voiceModeRef.current !== 'handsfree' ||
          userManuallyMutedRef.current ||
          audioController.isSynthesizing
        ) {
          return;
        }
        audioController
          .startStreaming(sessionIdRef.current, farmIdRef.current)
          .then(() => {
            if (voiceModeRef.current === 'handsfree' && !userManuallyMutedRef.current) {
              setListening(true);
            }
          })
          .catch((err) => {
            console.warn('[App] Clap activation notice:', err);
            setListening(false);
          });
      }
    });

    const handleFirstUserInteraction = () => {
      audioController.resumeAudioContext();
      window.removeEventListener('click', handleFirstUserInteraction);
      window.removeEventListener('keydown', handleFirstUserInteraction);
    };
    window.addEventListener('click', handleFirstUserInteraction);
    window.addEventListener('keydown', handleFirstUserInteraction);

    return () => {
      window.removeEventListener('click', handleFirstUserInteraction);
      window.removeEventListener('keydown', handleFirstUserInteraction);
      if (fetchTimeoutRef.current !== null) {
        clearTimeout(fetchTimeoutRef.current);
        fetchTimeoutRef.current = null;
      }
      if (activeAbortControllerRef.current) {
        activeAbortControllerRef.current.abort();
        activeAbortControllerRef.current = null;
      }
      audioController.destroy();
      setPlayingMessageId(null);
    };
  }, [addMessage, setAudioLevel, setListening, setPlayingMessageId, setProcessing, setSpeaking, setVadStatus, triggerInterruption]);

  const handleToggleVoiceMode = () => {
    const nextMode: VoiceMode = voiceModeRef.current === 'manual' ? 'handsfree' : 'manual';
    voiceModeRef.current = nextMode;
    setVoiceMode(nextMode);
    audioController.setVoiceMode(nextMode);
    if (nextMode === 'manual') {
      userManuallyMutedRef.current = true;
      setListening(false);
    }
  };

  const handleToggleMic = async () => {
    audioController.resumeAudioContext();

    if (isListeningRef.current) {
      userManuallyMutedRef.current = true;
      audioController.stopSpeaking();
      // In manual mode, stopping submits the recorded turn blob via POST /api/chat/audio if no WS/SR transcript fired.
      audioController.stopStreaming({ userInitiated: true, submitAudio: true });
      setSpeaking(false);
      setPlayingMessageId(null);
      setListening(false);
      return;
    }

    if (isSpeakingRef.current || audioController.isSynthesizing) {
      audioController.stopSpeaking();
      setSpeaking(false);
      setPlayingMessageId(null);
      triggerInterruption();
    }

    userManuallyMutedRef.current = false;
    try {
      await audioController.startStreaming(sessionIdRef.current, farmIdRef.current);
      if (!userManuallyMutedRef.current) {
        setListening(true);
      } else {
        audioController.stopStreaming({ userInitiated: true, submitAudio: false });
        setListening(false);
      }
    } catch {
      userManuallyMutedRef.current = true;
      setListening(false);
      addMessage({
        role: 'assistant',
        content: 'Could not access the microphone. Please grant microphone permissions in your browser.'
      });
    }
  };

  return (
    <div className={`app-container ${isSideChatOpen ? 'drawer-open' : ''} ${isLeftDiagramOpen ? 'left-diagram-open' : ''}`}>
      {/* Top Header with Theme Switcher, Diagrams & Status */}
      <Header
        theme={theme}
        onToggleTheme={toggleTheme}
        isSideChatOpen={isSideChatOpen}
        onToggleSideChat={() => setIsSideChatOpen(!isSideChatOpen)}
        isLeftDiagramOpen={isLeftDiagramOpen}
        onToggleLeftDiagram={() => setIsLeftDiagramOpen(!isLeftDiagramOpen)}
      />

      {/* LEFT-SIDE APACHE ECHARTS DATA VISUALIZATION DRAWER */}
      <LeftDiagramPanel
        isOpen={isLeftDiagramOpen}
        onClose={() => setIsLeftDiagramOpen(false)}
        activeMessage={activeDiagramMessage}
        theme={theme}
        farmId={farmId}
      />

      {/* Floating Trigger on Left Edge when Diagram Drawer is Closed */}
      {!isLeftDiagramOpen && (
        <button
          onClick={() => setIsLeftDiagramOpen(true)}
          className="floating-left-diagram-trigger"
          title="Open Visual Diagrams & Charts"
        >
          <BarChart3 size={17} className="text-cyan-400" />
          <span>Diagrams & Analytics</span>
        </button>
      )}

      {/* Main Workspace Layout */}
      <div className="main-workspace-grid">
        <main className="hero-stage-panel">
          <TalkingRagul3D
            onToggleMic={handleToggleMic}
            onSendQuery={(query) => {
              handleSendMessage(query);
              setIsSideChatOpen(true);
            }}
          />

          {/* Quick Chat Input Bar on Main Stage */}
          <div className="stage-quick-input-bar">
            <input
              type="text"
              className="chat-input"
              placeholder="Ask Ragul anything in English, தமிழ், or Tanglish..."
              value={inputValue}
              onChange={(e) => setInputValue(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && handleSendMessage()}
            />
            <select
              className="voice-lang-select"
              value={selectedLanguage}
              onChange={(e) => setSelectedLanguage(e.target.value as SpeechLanguage)}
              aria-label="Select voice and reply language"
              title="Voice & reply language"
            >
              <option value="auto">Auto</option>
              <option value="en">EN</option>
              <option value="ta">தமிழ்</option>
              <option value="tanglish">Tanglish</option>
              <option value="hi">हिन्दी</option>
              <option value="hinglish">Hinglish</option>
            </select>
            {isListening && (
              <div className="mic-level-meter" aria-label="Microphone audio level">
                <div
                  className="mic-level-fill"
                  style={{ width: `${Math.max(8, Math.round(audioLevel * 100))}%` }}
                />
              </div>
            )}
            <button
              type="button"
              className={`voice-mode-toggle-btn ${voiceMode === 'handsfree' ? 'mode-handsfree' : 'mode-manual'}`}
              onClick={handleToggleVoiceMode}
              aria-label={voiceMode === 'handsfree' ? 'Switch to manual voice mode' : 'Switch to hands-free voice mode'}
              aria-pressed={voiceMode === 'handsfree'}
              title={
                voiceMode === 'handsfree'
                  ? 'Hands-free mode active (mic resumes after replies). Click for Manual mode.'
                  : 'Manual mode active (mic stays muted after replies). Click for Hands-free mode.'
              }
            >
              <Radio size={14} />
              <span>{voiceMode === 'handsfree' ? 'Hands-free' : 'Manual'}</span>
            </button>
            <button
              className={`btn-icon ${isListening ? 'mic-active' : ''}`}
              onClick={handleToggleMic}
              aria-label={isListening ? 'Mute microphone' : 'Start listening'}
              aria-pressed={isListening}
              title={isListening ? 'Stop Listening' : 'Speak to Ragul'}
            >
              {isListening ? <MicOff size={18} /> : <Mic size={18} />}
            </button>
            <button
              className="btn-icon"
              onClick={() => {
                handleSendMessage();
                setIsSideChatOpen(true);
              }}
              disabled={!inputValue.trim() || isProcessing}
              title="Send Inquiry"
            >
              <Send size={16} />
            </button>
          </div>
        </main>

        {/* SLEEK SIDE CHAT & TELEMETRY PANEL (Docked or Floating on Mobile) */}
        <aside className={`side-chat-drawer ${isSideChatOpen ? 'open' : 'closed'}`}>
          <div className="drawer-header">
            <div className="drawer-tabs">
              <button
                className={`drawer-tab-btn ${activeSideTab === 'chat' ? 'active' : ''}`}
                onClick={() => setActiveSideTab('chat')}
              >
                <MessageSquare size={14} />
                <span>Chat History ({messages.length})</span>
              </button>
              <button
                className={`drawer-tab-btn ${activeSideTab === 'telemetry' ? 'active' : ''}`}
                onClick={() => setActiveSideTab('telemetry')}
              >
                <Activity size={14} />
                <span>Farm Telemetry</span>
              </button>
            </div>
            <button
              onClick={() => setIsSideChatOpen(false)}
              className="close-drawer-btn"
              title="Hide Side Panel"
            >
              <X size={18} />
            </button>
          </div>

          <div className="drawer-body">
            {activeSideTab === 'chat' ? (
              <div className="drawer-feed-container">
                <ConversationFeed />

                {/* Input in side drawer */}
                <div className="drawer-input-bar">
                  <input
                    type="text"
                    className="chat-input"
                    placeholder="Type follow-up query..."
                    value={inputValue}
                    onChange={(e) => setInputValue(e.target.value)}
                    onKeyDown={(e) => e.key === 'Enter' && handleSendMessage()}
                  />
                  <button
                    className="btn-icon"
                    onClick={() => handleSendMessage()}
                    disabled={!inputValue.trim() || isProcessing}
                  >
                    <Send size={16} />
                  </button>
                </div>
              </div>
            ) : (
              <div className="drawer-telemetry-container">
                <FarmTelemetryPanel />
              </div>
            )}
          </div>
        </aside>
      </div>

      {/* Floating Action Button to View Chat on Small Screens */}
      {!isSideChatOpen && (
        <button
          onClick={() => setIsSideChatOpen(true)}
          className="floating-chat-trigger"
          title="Open Dialogue History"
        >
          <MessageSquare size={20} />
          <span>View Chat History ({messages.length})</span>
        </button>
      )}
    </div>
  );
};
