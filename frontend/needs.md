# RAGUL Frontend - Current Functionality

## 1. Purpose

The RAGUL frontend is a voice-first, real-time dairy farm supervisor interface for a React 18 + TypeScript application served by Vite. It provides a conversational assistant, microphone and text queries, browser text-to-speech, live farm telemetry, cattle/vision analytics, proof images, and responsive dark/light layouts.

The frontend is focused on farm operations and currently uses a fixed farm context unless another farm ID is supplied through application state or browser storage.

## 2. Main Layout

The application displays:

- A minimal top header with the RAGUL brand, live supervisor status, listening/speaking indicators, theme controls, chat-panel control, and analytics control.
- A central interactive RAGUL character stage.
- A quick text-query bar in the main workspace.
- A docked chat and telemetry side panel.
- A slide-out analytics drawer for cattle data and charts.
- Mobile-friendly floating controls for opening chat or analytics.

## 3. Conversational Chat

### Text Chat

Users can enter questions in:

- English
- Tamil
- Tanglish
- Hindi
- Mixed-language dairy queries

Text can be submitted with the Enter key or send button. A request is disabled while RAGUL is processing or while the input is empty.

### Chat History

The side panel shows:

- User messages identified as “Sir”
- RAGUL assistant messages
- Message timestamps
- Thinking/analyzing status while a request is pending
- Auto-scrolling to the newest message
- Speaking and latest-message indicators
- Copy-response actions for assistant messages

Assistant responses support cleaned text formatting:

- Markdown bold text
- Paragraph and bullet formatting
- Markdown-style tables
- Removal of HTML fragments, code blocks, ASCII diagram blocks, emoji, and legacy chart blocks

Chat history is stored in the in-memory Zustand store for the current browser session. It is not persisted to browser storage across page reloads.

### Request Handling

The frontend sends chat questions to `POST /api/chat` with:

- `message`
- `language: "auto"`
- `session_id`
- `farm_id`

Implemented request behavior includes:

- Duplicate suppression for equivalent questions sent within five seconds
- Normalized duplicate matching for similar text
- Abort of an older in-flight request when a new question is sent
- A 25-second request timeout
- Explicit handling for backend HTTP errors, offline backend, cancellation, and timeout
- Automatic session-ID synchronization from the API response
- Copying proof images and tool metadata into the latest assistant message

## 4. Voice Interaction

### Microphone Control

Users can start or stop microphone streaming from:

- The central voice button
- The central character image
- The microphone button in the text bar
- The header/listening status behavior
- A detected clap or sharp sound

Microphone recording requires browser microphone permission.

### Audio Pipeline

The frontend:

- Captures 16 kHz mono PCM audio through the Web Audio API
- Enables echo cancellation, noise suppression, and automatic gain control
- Sends audio to `/ws/audio` through a WebSocket
- Includes the current session ID in the WebSocket query
- Uses browser speech recognition as a fallback where available
- Uses backend Groq Whisper transcripts when the WebSocket is connected
- Supports English, Tamil, Tanglish, Hindi, and mixed speech
- Performs a front-end noise gate to avoid sending low-energy room noise
- Detects high ambient noise and presents a microphone warning
- Detects clap-like sharp sounds to wake/start listening

### Voice Activity and Interruption

The frontend receives:

- VAD status updates
- Backend interrupt signals
- Backend speech transcripts

It supports barge-in behavior:

- Stopping RAGUL’s speech when the user speaks loudly
- Aborting the in-flight chat request
- Sending the next transcript as a new chat request
- Restarting listening after RAGUL finishes speaking
- Displaying listening, interrupting, and speaking states visually

### Text-to-Speech

RAGUL responses are spoken with browser `speechSynthesis`.

The frontend:

- Cleans emojis, markdown, URLs, code blocks, and symbols before speaking
- Applies dairy phonetic corrections for terms such as mastitis, estrus, fodder, silage, cattle, and Ragul
- Attempts to select an appropriate male English voice
- Uses a male voice when a matching system voice is available
- Keeps recognition armed where possible to allow voice interruption

## 5. RAGUL Character Stage

The central character component provides a holographic/3D-styled visual state based on conversation context.

Visual states include:

- Idle
- Listening
- Thinking/analyzing
- Speaking
- Greeting/wake-up
- Health/clinical alert
- Estrus/breeding advisory
- Nutrition/feed advisory

The character stage includes:

- Animated stage beams and podium effects
- Listening sonar effects
- Speaking orbit badges for milk, health, and nutrition
- A live equalizer
- A clean speech bubble showing a short preview of RAGUL’s response
- Animated microphone/status badges
- Quick inquiry chips for workers, milk, mastitis/health, and feed/milking timing

Clicking the character toggles the microphone. When greeting phrases are sent, the character can enter a wake-up animation.

## 6. Theme and Visual Preferences

The frontend supports:

- Dark mode
- Light mode
- Automatic application of the selected theme to the document root
- Persistence of the theme in `localStorage`

Persisted frontend keys:

- `ragul_theme`
- `ragul_session_id`
- `ragul_farm_id`

The default farm ID is `584cab92-d75d-4aa0-824a-c07423aa6453`. The default session ID is generated and stored in browser local storage.

## 7. Farm Telemetry Panel

The telemetry tab calls:

- `GET /api/farm/overview?farm_id=<farm_id>`
- `GET /api/farm/activities?farm_id=<farm_id>&limit=6`

It refreshes automatically every eight seconds.

The panel displays:

- Farm name
- Farm code
- Owner name
- Live AI status
- Connected camera count
- Monitored cattle count
- Total AI detections
- Active estrus/heat event count
- Feeding log count
- Recent estrus/heat alerts
- Alert cattle ID
- Camera ID
- Confidence
- Description
- Detection time
- Recent CAM01 activity feed
- Activity type
- Cattle ID
- Confidence percentage

When no estrus alerts are returned, the panel shows a calm-herd/no-active-sign message.

## 8. Analytics Drawer

The left analytics drawer requests `GET /api/farm/analytics?farm_id=<farm_id>`.

It provides:

- A closeable left-side drawer
- An expand/minimize control
- A manual refresh control
- Loading feedback
- Live Supabase record status

Summary metrics include:

- Total cattle
- Breed count
- Average body condition score
- Average weight

Analytics tabs:

### Breed/Census

- Donut chart
- Bar chart
- Breed breakdown
- Per-breed count
- Percentage share
- Hover interactions for chart highlighting

### Activity

- Cattle vision-detection chart
- Camera detection summary
- Peak cattle/activity details when supplied by the API

### Health and BCS

- Health and body-condition chart
- Average BCS information
- A static explanatory health-monitoring note

The selected tab may switch automatically based on keywords in the latest assistant response, such as:

- Today/yesterday/activity/camera/detection → Activity
- BCS/health/weight/disease/feed/nutrition → Health
- Number/count/cattle/breed/herd/status/overview → Census

The analytics drawer opens automatically for recognized current or previous-day farm-status questions.

## 9. CCTV Proof Images

When a chat or tool response includes proof images, the frontend:

- Uses `proof_images` or matching tool metadata
- Displays a responsive proof-image gallery
- Shows cattle ID badges
- Opens an image zoom modal
- Displays description, confidence, camera ID, and detection time
- Uses `image_url` directly for the image source

The zoom modal closes from the close button or by clicking outside the modal content.

## 10. Side Panels and Responsive Behavior

The frontend has:

- A chat/telemetry drawer on desktop
- A tab switcher for chat history and farm telemetry
- A floating chat-history button when the drawer is hidden
- A floating diagrams/analytics button when the analytics drawer is hidden
- A responsive dock/floating layout for smaller screens
- Independent open/close state for chat and analytics drawers

## 11. API Integration Summary

| Function | API |
|---|---|
| Chat query | `POST /api/chat` |
| Live microphone audio | `WebSocket /ws/audio` |
| Farm overview | `GET /api/farm/overview` |
| Recent farm activities | `GET /api/farm/activities` |
| Herd and analytics data | `GET /api/farm/analytics` |

The frontend uses Vite proxy configuration so `/api` and `/ws` requests are forwarded to the local backend:

- HTTP API target: `http://127.0.0.1:8000`
- WebSocket target: `ws://127.0.0.1:8000`

## 12. User Input Locations

The frontend accepts questions from:

- Main-stage text input
- Side-drawer text input
- Enter-key submission
- Quick RAGUL inquiry chips
- Voice recognition
- WebSocket backend transcription
- Character action button

## 13. Current State and Persistence

The frontend currently maintains:

- Theme preference
- Session ID
- Farm ID
- Chat messages
- Listening state
- Speaking state
- Processing state
- VAD status
- Interruption state
- Farm overview data
- Recent activities
- Analytics data

Messages, listening state, and live telemetry are not fully persisted across page reloads. Theme, session ID, and farm ID are stored in browser local storage.

## 14. Current Limitations

- The chat UI is not a formal authenticated login experience; it does not currently expose an account login/logout screen.
- User authentication is not used directly to select the farm from the frontend. A local default or stored farm ID is used.
- Chat history resets on reload because it is only stored in Zustand memory.
- Browser speech-recognition language support and installed voice quality vary by browser and operating system.
- TTS voice selection depends on voices available in the browser.
- The static health-tab explanation does not currently show a separately computed API health score.
- The frontend requires the FastAPI backend on port `8000` for chat, telemetry, analytics, and audio WebSocket features.
- Microphone and speech synthesis behavior may be blocked by browser permissions or insecure/non-localhost hosting contexts.
