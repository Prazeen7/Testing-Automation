# Session-Based Crawling Implementation Guide

## Overview
Your application now supports session-based crawling with automatic reconnection on page refresh. The backend runs crawls in background threads, and the frontend can reconnect to ongoing crawls even after a page refresh.

## What Was Implemented

### Backend Changes (app.py)

1. **Session Management System** (lines 34-79)
   - `CrawlSession` class to track crawl state
   - `crawl_sessions` dictionary to store active sessions
   - Thread-safe session management with locks

2. **Background Crawler Function** (lines 89-210)
   - `run_crawler_background()` runs crawls in separate threads
   - Updates session state continuously
   - Handles errors and cleanup automatically

3. **Updated Crawler Class** (line 213)
   - Now accepts optional `session` parameter
   - Automatically logs progress to session
   - Updates `current_page` and `progress` during crawling

4. **New API Endpoints**:
   - `POST /start-crawl` - Start new crawl, returns session_id
   - `GET /session/<session_id>` - Get current session state
   - `GET /stream-progress/<session_id>` - SSE endpoint for real-time updates

### Frontend Changes (session_frontend_update.js)

1. **Session Persistence**
   - Saves active sessions to localStorage
   - Restores sessions on page reload
   - Automatically reconnects to running crawls

2. **SSE (Server-Sent Events)**
   - Real-time progress updates
   - Automatic reconnection on connection loss
   - Proper cleanup when crawl completes

3. **Updated executeTest Function**
   - Uses new `/start-crawl` endpoint
   - Connects to SSE stream for updates
   - Handles errors and edge cases

## How to Integrate the Frontend

### Option 1: Replace executeTest function in index.html

1. Open `templates/index.html`
2. Find the `async function executeTest(id)` (around line 1383)
3. Replace it with the new version from `session_frontend_update.js`
4. Add the helper functions before executeTest:
   - `restoreActiveSessions()`
   - `saveSession()`
   - `removeSession()`
   - `connectToSession()`
5. Add to DOMContentLoaded event:
   ```javascript
   document.addEventListener('DOMContentLoaded', function() {
       // ... existing code ...
       restoreActiveSessions(); // Add this line
   });
   ```

### Option 2: Include as separate script

Add to `<head>` section of index.html:
```html
<script src="/static/session_frontend_update.js"></script>
```

Then create `static/session_frontend_update.js` with the provided code.

## Key Features

### 1. **Survives Page Refresh**
   - When user refreshes page during crawl, frontend reconnects automatically
   - No data loss, picks up exactly where it left off
   - Session ID stored in localStorage

### 2. **Real-Time Updates**
   - Progress bar updates based on actual crawl progress
   - Shows current page being crawled
   - Displays live logs from backend

### 3. **Error Handling**
   - Graceful handling of connection failures
   - Automatic reconnection attempts
   - Clear error messages to user

### 4. **Multiple Simultaneous Crawls**
   - Can run multiple crawls at once
   - Each has its own session
   - Independent progress tracking

## Testing the Implementation

1. **Start a crawl**:
   ```javascript
   // Click "Run Test" button on any website card
   ```

2. **Refresh the page during crawl**:
   - Crawl should continue in background
   - Frontend automatically reconnects
   - Progress resumes from current point

3. **Check session state manually**:
   ```bash
   curl http://localhost:5000/session/<session_id>
   ```

4. **Monitor SSE stream**:
   ```bash
   curl -N http://localhost:5000/stream-progress/<session_id>
   ```

## Deployment Considerations

### For Modal.com:
The implementation works perfectly with Modal's container environment. Sessions are stored in memory, so they persist for the lifetime of the container.

### For Production:
For production deployment, consider:

1. **Redis for Session Storage**:
   ```python
   import redis
   redis_client = redis.Redis(host='localhost', port=6379, db=0)

   # Store session
   redis_client.setex(
       f"session:{session_id}",
       3600,  # Expire after 1 hour
       json.dumps(session.to_dict())
   )
   ```

2. **Session Cleanup**:
   Add periodic cleanup for old sessions:
   ```python
   def cleanup_old_sessions():
       now = datetime.now()
       for session_id, session in list(crawl_sessions.items()):
           if (now - session.created_at).total_seconds() > 3600:
               del crawl_sessions[session_id]
   ```

3. **Rate Limiting**:
   Limit concurrent crawls per user/IP to prevent abuse

## API Documentation

### POST /start-crawl
Start a new crawl session.

**Request**:
```json
{
  "base_url": "https://example.com"
}
```

**Response**:
```json
{
  "session_id": "uuid-here",
  "status": "started",
  "message": "Crawl started in background"
}
```

### GET /session/<session_id>
Get current state of a crawl session.

**Response**:
```json
{
  "session_id": "uuid-here",
  "base_url": "https://example.com",
  "status": "running",  // initializing, running, completed, error
  "progress": 45,
  "current_page": "https://example.com/about",
  "logs": ["[10:30:45] Started crawl", "..."],
  "issues": [],
  "summary": {},
  "error": null
}
```

### GET /stream-progress/<session_id>
Server-Sent Events stream for real-time updates.

**Stream Format**:
```
data: {"session_id": "...", "status": "running", "progress": 45, ...}

data: {"session_id": "...", "status": "completed", "progress": 100, ...}

data: {"complete": true}
```

## Troubleshooting

### Issue: Session not found after refresh
**Solution**: Check browser localStorage for `activeCrawlSessions` key

### Issue: SSE connection keeps failing
**Solution**: Check firewall/proxy settings, ensure SSE is not blocked

### Issue: Multiple reconnection attempts
**Solution**: Check browser console for error messages, verify session_id is valid

### Issue: Progress stuck at same percentage
**Solution**: Backend may be processing large page, check backend logs

## Next Steps

1. Deploy updated code to Modal:
   ```bash
   modal deploy modal_website_testing.py
   ```

2. Test with a real website crawl

3. Monitor logs for any issues

4. Consider adding Redis for production use

## Support

For issues or questions:
- Check backend logs in console_log.txt
- Check browser console for JavaScript errors
- Verify session exists: `curl http://localhost:5000/session/<id>`
