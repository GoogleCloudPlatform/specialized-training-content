# Agent Proxy - Cloud Run Service

A production-ready solution for deploying Gemini platform agents with a React frontend, FastAPI proxy, and Identity-Aware Proxy (IAP) authentication.

## Architecture

This application uses a three-tier architecture with secure access controls:

```mermaid
graph TB
    subgraph User["User's Machine"]
        Client[React Client<br/>Browser]
    end
    
    subgraph GCP["Google Cloud Platform"]
        IAP[Identity-Aware Proxy<br/>IAP<br/>Authentication & Authorization]
        
        subgraph CloudRun["Cloud Run Service"]
            Static[Static File Server<br/>Serves React App<br/>dist/ folder]
            FastAPI[FastAPI Proxy<br/>main.py<br/>• /api/sessions<br/>• /api/query<br/>• /api/health]
        end
        
        subgraph AgentRuntime["Agent Runtime"]
            Agent[Agent Server<br/>• Agent serving<br/>• Tool Execution<br/>• Context Management]
        end
    end
    
    Client -->|HTTPS| IAP
    IAP -->|Authenticated Request| Static
    IAP -->|Authenticated Request| FastAPI
    FastAPI -->|Vertex AI SDK| Agent
    Agent -->|Streaming Response| FastAPI
    FastAPI -->|SSE Stream| IAP
    IAP -->|SSE Stream| Client

    style Client fill:#e1f5ff
    style IAP fill:#fff4e6
    style CloudRun fill:#e8f5e9
    style Static fill:#c8e6c9
    style FastAPI fill:#c8e6c9
    style Agent fill:#f3e5f5
```

### Key Components

1. **React Client (Browser)**: User interface running in the browser on the user's machine, handles chat interactions and displays streaming responses
2. **Identity-Aware Proxy (IAP)**: Google Cloud's authentication layer that validates users before allowing access to the Cloud Run service
3. **Cloud Run Service (Single Service)**: Hosts both the static React files and the FastAPI proxy endpoints in one deployment
4. **Gemini platform Agent Runtime**: Managed service hosting the agent (reasoning engine) with tools and capabilities
5. **Session Management**: Maintained by Gemini platform Agent Runtime across multiple interactions

## How the Client Works

The React client provides a simple chat interface for interacting with the Agent Runtime agent:

1. **Initialization**: When the page loads, the client is served from the Cloud Run proxy's `/` endpoint (static files from `dist/`)

2. **Session Creation**: Before sending the first message, the client creates a session (the proxy derives `user_id` from the verified IAP or OAuth token):
   ```javascript
   POST /api/sessions
   {}
   → { "session_id": "...", "user_id": "<verified-subject>" }
   ```

3. **Sending Queries**: User messages are sent to the proxy with session context:
   ```javascript
   POST /api/query
   {
     "session_id": "session-from-step-2",
     "message": "User's question"
   }
   ```

4. **Receiving Streaming Responses**: The proxy returns a Server-Sent Events (SSE) stream, allowing the client to display responses in real-time as the agent generates them. Each event contains structured data about the agent's thinking process and final response.

5. **State Management**: The client maintains the session ID and user ID throughout the conversation, ensuring continuity and context preservation.

## How the Proxy Works

The FastAPI proxy serves as the secure bridge between the client and Gemini platform Agent Runtime:

1. **Static File Serving**: Serves the built React application from the `dist/` directory at the root path (`/`)

2. **Session Management** (`/api/sessions`):
   - Verifies the caller's IAP JWT (`X-Goog-IAP-JWT-Assertion`) or Google OAuth ID token (`Authorization: Bearer ...`) and derives `user_id` strictly from the verified `sub` claim
   - Calls `remote_agent.async_create_session(user_id=...)` and records session ownership
   - Returns session ID and verified user ID to client for subsequent requests

3. **Query Streaming** (`/api/query`):
   - Verifies the caller's identity and session ownership, enforces message length and rate limits
   - Calls `remote_agent.async_stream_query()` using the verified `user_id`
   - Converts the async iterator of events into Server-Sent Events (SSE)
   - Streams events back to client in real-time
   - Each event includes type information and relevant data (text chunks, tool calls, etc.)

4. **Error Handling**: Wraps SDK calls with try/except blocks and returns generic HTTP error responses while logging diagnostics server-side

5. **CORS Configuration**: Restricted to explicit origins configured via `ALLOWED_ORIGINS` (disabled by default for same-origin serving)

The proxy is stateless—all session state is managed by Gemini platform Agent Runtime, making it easy to scale horizontally on Cloud Run.

## Environment Variables

| Variable | Description | Required |
|----------|-------------|----------|
| `GOOGLE_CLOUD_PROJECT` | Google Cloud Project ID | Yes |
| `GOOGLE_CLOUD_LOCATION` | Agent Platform endpoint location (e.g., `us-central1`) | Yes |
| `GOOGLE_CLOUD_STAGING_BUCKET` | GCS bucket for staging | Yes |
| `AGENT_RESOURCE_NAME` | Full resource name of the agent (e.g., `projects/<PROJECT_NUMBER>/locations/<LOCATION>/reasoningEngines/<ENGINE_ID>`) | Yes |
| `IAP_AUDIENCE` | Expected IAP JWT audience (`/projects/<PROJECT_NUMBER>/global/backendServices/<BACKEND_SERVICE_ID>` or Cloud Run service audience) | Yes (for IAP) |
| `GOOGLE_OAUTH_CLIENT_ID` | OAuth Client ID for `Authorization: Bearer` Google ID token verification | Yes (if using Bearer auth) |
| `ALLOWED_ORIGINS` | Comma-separated list of allowed CORS origins (wildcard `*` is ignored) | No (default: none) |
| `MAX_MESSAGE_LENGTH` | Maximum allowed prompt length in characters | No (default: 4000) |
| `RATE_LIMIT_REQUESTS` | Maximum requests per principal/IP per window | No (default: 20) |
| `RATE_LIMIT_WINDOW_SECONDS` | Sliding rate-limit window duration in seconds | No (default: 60) |
| `PORT` | Server port | No (default: 8080) |

## Deployment

### Prerequisites

1. An ADK agent deployed to Agent Runtime
2. Google Cloud project with Cloud Run and Agent Platform APIs enabled
3. Service account with permissions to access Agent Platform

### Deploy to Cloud Run

```bash
gcloud run deploy cloudrun-proxy \
    --source . \
    --region us-central1 \
    --no-allow-unauthenticated \
    --set-env-vars GOOGLE_CLOUD_PROJECT=<YOUR_PROJECT_ID>,GOOGLE_CLOUD_LOCATION=<YOUR_LOCATION>,GOOGLE_CLOUD_STAGING_BUCKET=<YOUR_PROJECT_ID>,AGENT_RESOURCE_NAME=projects/<YOUR_PROJECT_NUMBER>/locations/<YOUR_LOCATION>/reasoningEngines/<YOUR_ENGINE_ID>,IAP_AUDIENCE=/projects/<YOUR_PROJECT_NUMBER>/locations/<YOUR_LOCATION>/services/<YOUR_SERVICE_NAME>
```

### Configure Identity-Aware Proxy (IAP)

1. **Set up OAuth consent screen** in Google Cloud Console
2. **Enable IAP** for your Cloud Run service
3. **Add authorized users** who can access the application
4. **Confirm IAP audience and authentication** are configured on the service (`--no-allow-unauthenticated` and `IAP_AUDIENCE`).

## Local Development

1. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

2. **Set up environment variables:**
   ```bash
   cp .env.example .env
   # Edit .env with your values
   ```

3. **Run the server:**
   ```bash
   python main.py
   ```

The server will start on `http://localhost:8080`

## Security

- **IAP / OIDC JWT Verification**: Every `/api/sessions` and `/api/query` request must present a valid IAP assertion (`X-Goog-IAP-JWT-Assertion`) or Google ID token; `user_id` is derived strictly from the verified `sub` claim and session ownership is enforced server-side
- **Abuse Controls**: Message length caps (`MAX_MESSAGE_LENGTH`) and sliding-window rate limiting (`RATE_LIMIT_REQUESTS` / `RATE_LIMIT_WINDOW_SECONDS`) protect Agent Engine and Gemini quota
- **No API Keys in Client**: All Agent Runtime communication happens server-side
- **Stateless Proxy**: No sensitive data stored in the proxy service
- **Strict CORS & Headers**: Wildcard `*` CORS origins are rejected; `ALLOWED_ORIGINS` defaults to empty (same-origin only) and baseline security headers (`CSP`, `X-Frame-Options`, `X-Content-Type-Options`) are applied
