import { create } from 'zustand';

export interface ProofImageItem {
  activity_id?: string;
  cattle_id?: string;
  camera_id?: string;
  time?: string;
  confidence?: string;
  description?: string;
  image_url: string;
}

export interface ChatMessageItem {
  id: string;
  role: 'user' | 'assistant' | 'system';
  content: string;
  audioUrl?: string;
  speechText?: string;
  language?: string;
  tool_meta?: any;
  proof_images?: ProofImageItem[];
  timestamp: string;
}

export interface EstrusAlert {
  cattle_id: string;
  camera: string;
  time: string;
  confidence: string;
  description: string;
}

export interface FarmOverviewData {
  source?: string;
  farm_id?: string;
  farm_name: string;
  farm_code: string;
  owner_name: string;
  location: string;
  monitored_cattle_count: number;
  cattle_list: string[];
  total_activities_detected: number;
  active_estrus_count: number;
  active_estrus_alerts: EstrusAlert[];
  feeding_activity_count: number;
  cameras_connected: number;
  cameras: Array<{
    id: string;
    camera_name: string;
    location_description?: string;
    is_active: boolean;
  }>;
}

export type VoiceMode = 'manual' | 'handsfree';
export type SpeechLanguage = 'auto' | 'en' | 'ta' | 'hi' | 'tanglish' | 'hinglish';

interface RagulState {
  sessionId: string;
  farmId: string;
  messages: ChatMessageItem[];
  voiceMode: VoiceMode;
  selectedLanguage: SpeechLanguage;
  audioLevel: number;
  isListening: boolean;
  isSpeaking: boolean;
  playingMessageId: string | null;
  isProcessing: boolean;
  vadStatus: string;
  interrupted: boolean;
  farmOverview: FarmOverviewData | null;

  // Actions
  setSessionId: (sessionId: string) => void;
  setFarmId: (farmId: string) => void;
  addMessage: (message: Omit<ChatMessageItem, 'id' | 'timestamp'> & { id?: string }) => void;
  setVoiceMode: (mode: VoiceMode) => void;
  setSelectedLanguage: (lang: SpeechLanguage) => void;
  setAudioLevel: (level: number) => void;
  setListening: (listening: boolean) => void;
  setSpeaking: (speaking: boolean) => void;
  setPlayingMessageId: (id: string | null) => void;
  setProcessing: (processing: boolean) => void;
  setVadStatus: (status: string) => void;
  triggerInterruption: () => void;
  setFarmOverview: (data: FarmOverviewData) => void;
  clearMessages: () => void;
}

export const useRagulStore = create<RagulState>((set) => ({
  sessionId: localStorage.getItem('ragul_session_id') || `session_${Math.random().toString(36).substring(2, 11)}`,
  farmId: localStorage.getItem('ragul_farm_id') || '584cab92-d75d-4aa0-824a-c07423aa6453',
  messages: [
    {
      id: 'welcome-1',
      role: 'assistant',
      content: "Hello! I am **RAGUL**, your PashuX AI Dairy Farm Supervisor. How can I help you and your herd today?",
      timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
    }
  ],
  voiceMode: 'manual',
  selectedLanguage: 'auto',
  audioLevel: 0,
  isListening: false,
  isSpeaking: false,
  playingMessageId: null,
  isProcessing: false,
  vadStatus: 'idle',
  interrupted: false,
  farmOverview: null,

  setSessionId: (sessionId: string) => {
    localStorage.setItem('ragul_session_id', sessionId);
    set({ sessionId });
  },

  setFarmId: (farmId: string) => {
    localStorage.setItem('ragul_farm_id', farmId);
    set({ farmId });
  },

  addMessage: (msg) => {
    set((state) => ({
      messages: [
        ...state.messages,
        {
          ...msg,
          id: msg.id ?? Math.random().toString(36).substring(2, 9),
          timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
        }
      ]
    }));
  },

  setVoiceMode: (voiceMode) => set({ voiceMode }),
  setSelectedLanguage: (selectedLanguage) => set({ selectedLanguage }),
  setAudioLevel: (audioLevel) => set({ audioLevel }),
  setListening: (isListening) => set({ isListening }),
  setSpeaking: (isSpeaking) => set({ isSpeaking }),
  setPlayingMessageId: (playingMessageId) => set({ playingMessageId }),
  setProcessing: (isProcessing) => set({ isProcessing }),
  setVadStatus: (vadStatus) => set({ vadStatus }),
  triggerInterruption: () => set(() => ({ interrupted: true, isSpeaking: false })),
  setFarmOverview: (farmOverview) => set({ farmOverview }),
  clearMessages: () => set({ messages: [] })
}));
