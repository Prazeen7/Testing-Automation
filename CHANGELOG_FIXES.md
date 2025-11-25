# Recent Fixes and Enhancements

## Date: 2025-11-25

### Issues Fixed

#### 1. Iframe Auto-Refresh During Tests ✅
**Problem:** The iframe was completely refreshing when tests were run, causing unnecessary reloads.

**Solution:** Modified `forceCheckFooterLink()` function in `templates/index.html` (line 1000-1032)
- Changed from full card re-render (`cardElement.innerHTML = generateFooterCardHTML(config)`)
- Now only updates iframe `src` attribute with cache-busting parameter
- Updates status section without destroying and recreating the iframe
- Prevents jarring refresh experience for users

**Impact:**
- Smoother user experience during testing
- Iframes no longer flash/reload when running tests
- Maintains iframe state while updating validation results

---

#### 2. Persistent Log Storage with Timestamps ✅
**Problem:** Logs and reports were only saved temporarily and lost after server restart or container recycling.

**Solution:** Implemented comprehensive persistent logging system in `app.py`

**New Functions Added:**
- `get_storage_path()` (line 182-187): Detects if running on Modal (/data volume) or locally
- `get_logs_directory()` (line 189-194): Creates/returns crawl_logs directory
- `get_timestamped_filename()` (line 196-202): Generates timestamped filenames

**Filename Format:**
```
YYYYMMDD_HHMMSS_domain_name_sessionID.txt
```
Example: `20251125_143052_example_com_a1b2c3d4.txt`

**Storage Location:**
- **Modal:** `/data/crawl_logs/` (persistent volume)
- **Local:** `./crawl_logs/` (current directory)

**What Gets Saved:**
1. **Console Logs** - All crawler output with timestamps
2. **Detailed Reports** - Comprehensive crawl reports with:
   - Pages visited count
   - Links tested
   - Broken links, buttons, images
   - JavaScript errors
   - Full error details

**Session Updates:**
- Added `log_filename` and `report_filename` fields to `CrawlSession` class
- These are serialized and available via `/session/<session_id>` endpoint

---

### New API Endpoints

#### 1. List All Saved Logs
```
GET /logs/list
```

**Response:**
```json
{
  "logs": [
    {
      "filename": "20251125_143052_example_com_a1b2c3d4.txt",
      "size": 15234,
      "modified": "2025-11-25T14:30:52",
      "created": "2025-11-25T14:30:52",
      "timestamp": "20251125_143052",
      "domain": "example_com",
      "session_id_short": "a1b2c3d4"
    }
  ],
  "reports": [...],
  "total": 10
}
```

#### 2. Download Log File
```
GET /logs/download/<filename>
```

**Returns:** File download with proper Content-Disposition headers

**Security:** Path traversal protection - rejects filenames containing `..`, `/`, or `\`

#### 3. View Log Content
```
GET /logs/view/<filename>
```

**Response:**
```json
{
  "filename": "20251125_143052_example_com_a1b2c3d4.txt",
  "content": "CRAWL STARTED: 2025-11-25 14:30:52\n...",
  "size": 15234,
  "modified": "2025-11-25T14:30:52",
  "created": "2025-11-25T14:30:52"
}
```

---

### Files Modified

1. **templates/index.html**
   - Line 1000-1032: Fixed `forceCheckFooterLink()` iframe refresh issue

2. **app.py**
   - Line 51-72: Added `log_filename` and `report_filename` to `CrawlSession`
   - Line 80-98: Updated `to_dict()` to include filenames
   - Line 100-117: Updated `serialize()` to include filenames
   - Line 119-145: Updated `deserialize()` to include filenames
   - Line 181-204: Added persistent storage helper functions
   - Line 329-360: Added persistent log saving in `run_crawler_background()`
   - Line 2501-2615: Added 3 new API endpoints for log management

---

### Usage Instructions

#### For Developers

**Accessing Saved Logs Programmatically:**
```python
import requests

# List all logs
response = requests.get('https://your-modal-url/logs/list')
logs = response.json()

# Download specific log
response = requests.get('https://your-modal-url/logs/download/20251125_143052_example_com_a1b2c3d4.txt')
log_content = response.text

# View log with metadata
response = requests.get('https://your-modal-url/logs/view/20251125_143052_example_com_a1b2c3d4.txt')
log_data = response.json()
print(log_data['content'])
```

**Checking Session for Log Files:**
```python
response = requests.get('https://your-modal-url/session/SESSION_ID')
session = response.json()

if session.get('log_filename'):
    log_url = f"https://your-modal-url/logs/download/{session['log_filename']}"
    report_url = f"https://your-modal-url/logs/download/{session['report_filename']}"
```

#### On Modal

**Accessing the Persistent Volume:**
```bash
# Deploy your app
modal deploy modal_website_testing.py

# Check the volume
modal volume ls website-testing-data

# List files in volume
modal run modal_website_testing.py --cmd "ls -lh /data/crawl_logs"
```

**Downloading Logs from Modal:**
```bash
# Via API
curl https://your-modal-url/logs/list

# Download specific log
curl -O https://your-modal-url/logs/download/FILENAME.txt
```

---

### Testing the Fixes

#### Test 1: Iframe Refresh Fix
1. Open your application
2. Navigate to Footer Links tab
3. Add a test link
4. Click "Run Test" or "Force Check"
5. ✅ Verify iframe doesn't flash/reload completely
6. ✅ Status updates smoothly without iframe refresh

#### Test 2: Persistent Logs
1. Start a crawl via `/start-crawl` endpoint
2. Wait for completion
3. Check session data: `GET /session/<session_id>`
4. ✅ Verify `log_filename` and `report_filename` are populated
5. List logs: `GET /logs/list`
6. ✅ Verify your log files appear in the list
7. Download log: `GET /logs/download/<filename>`
8. ✅ Verify log contains crawl data with timestamps

#### Test 3: Modal Persistence
1. Deploy to Modal: `modal deploy modal_website_testing.py`
2. Run a crawl via the Modal URL
3. Stop/restart the Modal app
4. Call `/logs/list`
5. ✅ Verify logs persist across restarts

---

### Benefits

✅ **Iframe Fix:**
- Better user experience
- No more jarring refreshes during tests
- Faster validation updates

✅ **Persistent Logs:**
- Historical record of all crawls
- Logs survive server restarts
- Easy access via API
- Timestamped for auditing
- Works locally and on Modal

✅ **Developer Experience:**
- RESTful API for log access
- Secure file handling
- Automatic directory creation
- Fallback for local development

---

### Future Enhancements

Potential improvements:
- Log rotation and cleanup (auto-delete old logs)
- Compression for large log files
- Web UI for browsing logs
- Search functionality for logs
- Export logs to CSV/JSON
- Log streaming endpoint
- Aggregate statistics across multiple crawls

---

### Troubleshooting

**Logs not saving?**
- Check if `/data` directory exists (Modal) or `./crawl_logs` (local)
- Verify write permissions
- Check session logs for "Failed to save to persistent storage" warnings

**Can't access logs?**
- Verify filename doesn't contain special characters
- Check `/logs/list` endpoint to see available files
- Ensure Modal volume is properly mounted

**Iframe still refreshing?**
- Clear browser cache
- Check that HTML template was properly updated
- Verify no other code is triggering full re-render

---

### Notes

- Log filenames are sanitized (domain dots and colons replaced with underscores)
- Maximum of 50 most recent logs shown in session API response
- Full logs saved to persistent storage
- Path traversal attacks prevented in download endpoints
- All timestamps in ISO 8601 format
