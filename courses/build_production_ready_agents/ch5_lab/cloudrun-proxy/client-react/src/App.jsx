import React, { useState, useEffect, useRef } from 'react';
import { fetchEventSource } from '@microsoft/fetch-event-source';
import { marked } from 'marked';
import './App.css';

const API_BASE_URL = import.meta.env.VITE_API_URL || '/api';
const MAX_MESSAGE_LENGTH = 4000;

/**
 * Sanitize external link hrefs so only http/https links are clickable.
 */
function safeHref(href) {
  if (typeof href !== 'string') return null;
  try {
    const parsed = new URL(href, window.location.origin);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href;
    }
  } catch {
    return null;
  }
  return null;
}

/**
 * Render marked inline tokens as React JSX elements.
 */
function renderInlineTokens(tokens, keyPrefix = 'inline') {
  if (!Array.isArray(tokens)) return null;
  return tokens.map((token, idx) => {
    const key = `${keyPrefix}-${idx}`;
    switch (token.type) {
      case 'text':
        return token.tokens ? (
          <React.Fragment key={key}>{renderInlineTokens(token.tokens, key)}</React.Fragment>
        ) : (
          <React.Fragment key={key}>{token.text}</React.Fragment>
        );
      case 'strong':
        return <strong key={key}>{renderInlineTokens(token.tokens, key)}</strong>;
      case 'em':
        return <em key={key}>{renderInlineTokens(token.tokens, key)}</em>;
      case 'del':
        return <del key={key}>{renderInlineTokens(token.tokens, key)}</del>;
      case 'codespan':
        return <code key={key}>{token.text}</code>;
      case 'br':
        return <br key={key} />;
      case 'link': {
        const href = safeHref(token.href);
        if (!href) {
          return <React.Fragment key={key}>{token.text || ''}</React.Fragment>;
        }
        return (
          <a key={key} href={href} target="_blank" rel="noopener noreferrer">
            {renderInlineTokens(token.tokens, key) || token.text}
          </a>
        );
      }
      case 'html':
      default:
        return <React.Fragment key={key}>{token.raw || token.text || ''}</React.Fragment>;
    }
  });
}

/**
 * Render Markdown block tokens as React JSX elements.
 */
function SafeMarkdown({ content }) {
  if (!content) return null;
  const tokens = marked.lexer(content);
  return tokens.map((token, idx) => {
    const key = `block-${idx}`;
    switch (token.type) {
      case 'heading': {
        const Tag = `h${Math.min(Math.max(token.depth || 1, 1), 6)}`;
        return <Tag key={key}>{renderInlineTokens(token.tokens, key)}</Tag>;
      }
      case 'paragraph':
        return <p key={key}>{renderInlineTokens(token.tokens, key)}</p>;
      case 'list': {
        const ListTag = token.ordered ? 'ol' : 'ul';
        return (
          <ListTag key={key} start={token.ordered && token.start !== 1 ? token.start : undefined}>
            {token.items.map((item, itemIdx) => (
              <li key={`${key}-${itemIdx}`}>
                {renderInlineTokens(item.tokens, `${key}-${itemIdx}`)}
              </li>
            ))}
          </ListTag>
        );
      }
      case 'blockquote':
        return (
          <blockquote key={key}>
            {renderInlineTokens(token.tokens, key)}
          </blockquote>
        );
      case 'code':
        return (
          <pre key={key}>
            <code>{token.text}</code>
          </pre>
        );
      case 'hr':
        return <hr key={key} />;
      case 'space':
        return null;
      case 'html':
      default:
        return <p key={key}>{token.raw || token.text || ''}</p>;
    }
  });
}

/**
 * Main App Component
 * Handles agent session management and message streaming
 */
function App() {
  const [sessionId, setSessionId] = useState(null);
  const [authError, setAuthError] = useState('');
  const [chatHistory, setChatHistory] = useState([]);
  const [inputValue, setInputValue] = useState('');
  const [isStreaming, setIsStreaming] = useState(false);
  const [streamingText, setStreamingText] = useState('');
  const chatMessagesRef = useRef(null);

  // Initialize session on component mount
  useEffect(() => {
    createSession();
  }, []);

  // Auto-scroll to bottom when chat updates
  useEffect(() => {
    if (chatMessagesRef.current) {
      chatMessagesRef.current.scrollTop = chatMessagesRef.current.scrollHeight;
    }
  }, [chatHistory, streamingText]);

  /**
   * Create a new agent session
   */
  const createSession = async () => {
    try {
      const response = await fetch(`${API_BASE_URL}/sessions`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({})
      });

      if (!response.ok) {
        if (response.status === 401) {
          setAuthError('Authentication required. Please sign in through IAP.');
        } else if (response.status === 429) {
          setAuthError('Rate limit exceeded. Please wait and reload.');
        } else {
          setAuthError('Unable to initialize session.');
        }
        return;
      }

      const data = await response.json();
      setAuthError('');
      setSessionId(data.session_id);
    } catch (error) {
      setAuthError('Failed to connect to proxy server.');
      console.error('Failed to create session:', error);
    }
  };

  /**
   * Send message to agent and handle streaming response
   */
  const sendMessage = async () => {
    const message = inputValue.trim();
    if (!message || !sessionId) return;

    // Add user message to chat history
    setChatHistory(prev => [...prev, { role: 'user', content: message }]);
    setInputValue('');
    setIsStreaming(true);
    setStreamingText('');

    let accumulatedText = '';

    try {
      await fetchEventSource(`${API_BASE_URL}/query`, {
        method: 'POST',
        credentials: 'same-origin',
        openWhenHidden: true,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: sessionId,
          message: message
        }),

        onmessage(event) {
          try {
            const data = JSON.parse(event.data);

            // Extract text from the event
            let textContent = '';

            // Check for content.parts[0].text (Gemini response structure)
            if (data.content?.parts && Array.isArray(data.content.parts) && data.content.parts.length > 0) {
              const part = data.content.parts[0];
              textContent = part.text || part;
            }
            // Fallback to other possible text fields
            else if (data.text) {
              textContent = data.text;
            } else if (data.message) {
              textContent = data.message;
            }

            // Add text to accumulated content
            if (textContent) {
              accumulatedText += textContent;
              setStreamingText(accumulatedText);
            }

            // Finalize when server signals last event
            if (data.is_final && accumulatedText) {
              setChatHistory(prev => [...prev, { role: 'agent', content: accumulatedText }]);
              setIsStreaming(false);
              setStreamingText('');
            }
          } catch (err) {
            console.error('Error parsing event:', err);
          }
        },

        onerror(err) {
          console.error('SSE error:', err);
          setIsStreaming(false);
          throw err;
        }
      });
    } catch (error) {
      console.error('Failed to send message:', error);
      if (accumulatedText) {
        setChatHistory(prev => [...prev, { role: 'agent', content: accumulatedText }]);
      }
      setIsStreaming(false);
      setStreamingText('');
    }
  };

  /**
   * Handle Enter key to send message
   */
  const handleKeyDown = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  };

  /**
   * Render a single message
   */
  const renderMessage = (msg, index) => {
    const label = msg.role === 'user' ? '💬 You' : '🤖 Agent';

    return (
      <div key={index} className={`message ${msg.role}`}>
        <div className="label">{label}</div>
        <div className="content">
          {msg.role === 'agent' ? (
            <SafeMarkdown content={msg.content} />
          ) : (
            <div>{msg.content}</div>
          )}
        </div>
      </div>
    );
  };

  return (
    <div className="app-container">
      <div className="chat-panel">
        <div className="header">
          <h1>Vertex AI Agent Client</h1>
          {sessionId && <div className="session-info">Session: {sessionId.slice(0, 8)}...</div>}
        </div>

        <div className="chat-messages" ref={chatMessagesRef}>
          {authError ? (
            <div className="empty-state">{authError}</div>
          ) : chatHistory.length === 0 && !isStreaming ? (
            <div className="empty-state">No messages yet. Start chatting!</div>
          ) : (
            <>
              {chatHistory.map((msg, index) => renderMessage(msg, index))}
              
              {isStreaming && (
                <div className="message agent streaming">
                  <div className="label">🤖 Agent</div>
                  <div className="content">
                    <SafeMarkdown content={streamingText || ''} />
                    <span className="streaming-cursor"></span>
                  </div>
                </div>
              )}
            </>
          )}
        </div>

        <div className="input-area">
          <textarea
            id="messageInput"
            placeholder="Type your message..."
            value={inputValue}
            maxLength={MAX_MESSAGE_LENGTH}
            onChange={(e) => setInputValue(e.target.value)}
            onKeyDown={handleKeyDown}
            disabled={!sessionId || isStreaming}
          />
          <button 
            onClick={sendMessage}
            disabled={!sessionId || isStreaming || !inputValue.trim()}
          >
            Send
          </button>
        </div>
      </div>
    </div>
  );
}

export default App;
