// Updated JavaScript for session-based crawling with reconnection support
// This code replaces the executeTest function and adds session management

// Session management
let activeSessions = {}; // Track active sessions per config ID

// Check for existing sessions on page load
function restoreActiveSessions() {
    const savedSessions = localStorage.getItem('activeCrawlSessions');
    if (savedSessions) {
        try {
            const sessions = JSON.parse(savedSessions);
            Object.entries(sessions).forEach(([configId, sessionId]) => {
                // Check if session is still active
                fetch(`/session/${sessionId}`)
                    .then(response => response.json())
                    .then(sessionData => {
                        if (sessionData.status === 'running' || sessionData.status === 'initializing') {
                            // Reconnect to this session
                            console.log(`Reconnecting to session ${sessionId} for config ${configId}`);
                            activeSessions[configId] = sessionId;
                            connectToSession(configId, sessionId);
                        } else {
                            // Session completed, remove from storage
                            delete sessions[configId];
                            localStorage.setItem('activeCrawlSessions', JSON.stringify(sessions));
                        }
                    })
                    .catch(err => {
                        console.error(`Failed to restore session ${sessionId}:`, err);
                        delete sessions[configId];
                        localStorage.setItem('activeCrawlSessions', JSON.stringify(sessions));
                    });
            });
        } catch (e) {
            console.error('Failed to parse saved sessions:', e);
            localStorage.removeItem('activeCrawlSessions');
        }
    }
}

// Save session to localStorage
function saveSession(configId, sessionId) {
    const savedSessions = JSON.parse(localStorage.getItem('activeCrawlSessions') || '{}');
    savedSessions[configId] = sessionId;
    localStorage.setItem('activeCrawlSessions', JSON.stringify(savedSessions));
}

// Remove session from localStorage
function removeSession(configId) {
    const savedSessions = JSON.parse(localStorage.getItem('activeCrawlSessions') || '{}');
    delete savedSessions[configId];
    localStorage.setItem('activeCrawlSessions', JSON.stringify(savedSessions));
}

// Connect to an existing or new session via SSE
function connectToSession(configId, sessionId) {
    const config = websiteConfigs.find(c => c.id === configId);
    if (!config) return;

    updateCardStatus(configId, 'running');
    renderAllCards();
    updateGlobalStatus();

    // Create EventSource for SSE
    const eventSource = new EventSource(`/stream-progress/${sessionId}`);

    eventSource.onmessage = function(event) {
        try {
            const data = JSON.parse(event.data);

            // Check if crawl is complete
            if (data.complete) {
                eventSource.close();
                removeSession(configId);
                return;
            }

            // Update progress
            if (data.progress !== undefined) {
                const message = data.current_page ?
                    `Crawling: ${data.current_page.substring(0, 50)}...` :
                    data.logs && data.logs.length > 0 ?
                        data.logs[data.logs.length - 1] :
                        'Processing...';

                updateProgress(configId, data.progress, message);
            }

            // Check status
            if (data.status === 'completed') {
                config.status = 'success';
                config.report = data.report || '';
                config.lastTested = data.completed_at || new Date().toISOString();
                config.issues = data.issues || [];
                config.screenshot = data.screenshot;
                config.summary = data.summary;

                updateProgress(configId, 100, 'Testing completed successfully!');
                updateCardStatus(configId, config.issues.length > 0 ? 'error' : 'success');

                eventSource.close();
                removeSession(configId);

                renderAllCards();
                saveConfig();

            } else if (data.status === 'error') {
                config.status = 'error';
                config.report = `Error: ${data.error}`;
                config.issues = [{
                    type: 'System Error',
                    description: data.error,
                    url: config.url
                }];

                updateProgress(configId, 0, 'Testing failed');
                updateCardStatus(configId, 'error');

                eventSource.close();
                removeSession(configId);

                renderAllCards();
                saveConfig();
            }

        } catch (error) {
            console.error('Error parsing SSE data:', error);
        }
    };

    eventSource.onerror = function(error) {
        console.error('SSE connection error:', error);

        // Check if session is still active
        fetch(`/session/${sessionId}`)
            .then(response => response.json())
            .then(sessionData => {
                if (sessionData.status === 'completed' || sessionData.status === 'error') {
                    // Session finished, update UI with final state
                    eventSource.close();
                    removeSession(configId);

                    if (sessionData.status === 'completed') {
                        config.status = 'success';
                        config.report = sessionData.report || '';
                        config.issues = sessionData.issues || [];
                        config.screenshot = sessionData.screenshot;
                        updateCardStatus(configId, config.issues.length > 0 ? 'error' : 'success');
                    } else {
                        config.status = 'error';
                        config.report = `Error: ${sessionData.error}`;
                        updateCardStatus(configId, 'error');
                    }

                    renderAllCards();
                    saveConfig();
                } else {
                    // Temporary error, try to reconnect
                    console.log('Attempting to reconnect...');
                    setTimeout(() => {
                        eventSource.close();
                        connectToSession(configId, sessionId);
                    }, 3000);
                }
            })
            .catch(err => {
                console.error('Failed to check session status:', err);
                eventSource.close();
                updateCardStatus(configId, 'error');
                removeSession(configId);
            });
    };
}

// Updated executeTest function
async function executeTest(id) {
    const config = websiteConfigs.find(c => c.id === id);
    if (!config || !config.url) return;

    // Check if already running
    if (activeSessions[id]) {
        console.log(`Test already running for ${id}, reconnecting...`);
        connectToSession(id, activeSessions[id]);
        return;
    }

    try {
        // Start new crawl session
        const response = await fetch('/start-crawl', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                base_url: config.url
            })
        });

        const data = await response.json();

        if (response.ok && data.session_id) {
            activeSessions[id] = data.session_id;
            saveSession(id, data.session_id);

            // Connect to SSE stream
            connectToSession(id, data.session_id);
        } else {
            throw new Error(data.error || 'Failed to start crawl');
        }

    } catch (error) {
        console.error('Error starting crawl:', error);
        config.status = 'error';
        config.report = `Error: ${error.message}`;
        config.issues = [{
            type: 'Connection Error',
            description: error.message,
            url: config.url
        }];
        updateProgress(id, 0, 'Testing failed');
        updateCardStatus(id, 'error');
        renderAllCards();
        saveConfig();
    }
}

// Call this when page loads
document.addEventListener('DOMContentLoaded', function() {
    // ... existing initialization code ...

    // Restore any active sessions
    restoreActiveSessions();
});
