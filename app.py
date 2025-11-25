from flask import Flask, render_template, request, jsonify
import os
import json
from datetime import datetime
from urllib.parse import urlparse, urljoin
from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.action_chains import ActionChains
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    TimeoutException,
    WebDriverException,
    NoSuchElementException,
    StaleElementReferenceException,
    ElementNotInteractableException,
)
import requests
import time
import re
import base64
import hashlib
import threading
import uuid
from queue import Queue
from flask import Response, stream_with_context

app = Flask(__name__)

# --- SESSION MANAGEMENT FOR PERSISTENT CRAWLS ---
# In-memory cache for active sessions (for thread/driver references)
crawl_sessions_cache = {}  # Store non-serializable session data
session_lock = threading.Lock()

def get_sessions_dict():
    """Get Modal Dict for session storage, falls back to in-memory dict for local dev"""
    # Try to get Modal Dict from Flask config (available when deployed on Modal)
    modal_dict = app.config.get('MODAL_SESSIONS_DICT')
    if modal_dict is not None:
        return modal_dict

    # Fallback to in-memory dict for local development
    if not hasattr(app, '_local_sessions_dict'):
        app._local_sessions_dict = {}
    return app._local_sessions_dict

class CrawlSession:
    """Manages a single crawl session that can survive frontend refreshes"""
    def __init__(self, session_id, base_url):
        self.session_id = session_id
        self.base_url = base_url
        self.status = "initializing"  # initializing, running, completed, error, stopped
        self.progress = 0
        self.current_page = ""
        self.logs = []
        self.crawler = None
        self.report = None
        self.screenshot = None
        self.issues = []
        self.summary = {}
        self.error = None
        self.thread = None
        self.driver = None
        self.should_stop = False  # Flag to signal the crawler to stop
        self.created_at = datetime.now()
        self.completed_at = None
        self.log_filename = None  # Persistent log file name
        self.report_filename = None  # Persistent report file name

    def add_log(self, message):
        """Add a log message to the session"""
        timestamp = datetime.now().strftime("%H:%M:%S")
        log_entry = f"[{timestamp}] {message}"
        self.logs.append(log_entry)

    def to_dict(self):
        """Convert session to dictionary for JSON response"""
        return {
            'session_id': self.session_id,
            'base_url': self.base_url,
            'status': self.status,
            'progress': self.progress,
            'current_page': self.current_page,
            'logs': self.logs[-50:],  # Last 50 logs
            'report': self.report,
            'screenshot': self.screenshot,
            'issues': self.issues,
            'summary': self.summary,
            'error': self.error,
            'log_filename': self.log_filename,
            'report_filename': self.report_filename,
            'created_at': self.created_at.isoformat(),
            'completed_at': self.completed_at.isoformat() if self.completed_at else None
        }

    def serialize(self):
        """Serialize session for storage in Modal Dict (all data, excluding non-serializable fields)"""
        return {
            'session_id': self.session_id,
            'base_url': self.base_url,
            'status': self.status,
            'progress': self.progress,
            'current_page': self.current_page,
            'logs': self.logs,  # Store ALL logs for persistence
            'report': self.report,
            'screenshot': self.screenshot,
            'issues': self.issues,
            'summary': self.summary,
            'error': self.error,
            'should_stop': self.should_stop,
            'log_filename': self.log_filename,
            'report_filename': self.report_filename,
            'created_at': self.created_at.isoformat(),
            'completed_at': self.completed_at.isoformat() if self.completed_at else None
        }

    @classmethod
    def deserialize(cls, data):
        """Deserialize session from Modal Dict storage"""
        session = cls(data['session_id'], data['base_url'])
        session.status = data.get('status', 'initializing')
        session.progress = data.get('progress', 0)
        session.current_page = data.get('current_page', '')
        session.logs = data.get('logs', [])
        session.report = data.get('report')
        session.screenshot = data.get('screenshot')
        session.issues = data.get('issues', [])
        session.summary = data.get('summary', {})
        session.error = data.get('error')
        session.should_stop = data.get('should_stop', False)
        session.log_filename = data.get('log_filename')
        session.report_filename = data.get('report_filename')

        # Parse datetime strings
        created_at_str = data.get('created_at')
        if created_at_str:
            session.created_at = datetime.fromisoformat(created_at_str)

        completed_at_str = data.get('completed_at')
        if completed_at_str:
            session.completed_at = datetime.fromisoformat(completed_at_str)

        return session

# --- SESSION STORAGE HELPERS ---
def save_session(session):
    """Save session to persistent storage (Modal Dict or local fallback)"""
    sessions_dict = get_sessions_dict()
    sessions_dict[session.session_id] = session.serialize()

def load_session(session_id):
    """Load session from persistent storage"""
    sessions_dict = get_sessions_dict()
    session_data = sessions_dict.get(session_id)

    if not session_data:
        return None

    # Deserialize the session
    session = CrawlSession.deserialize(session_data)

    # Restore non-serializable fields from cache if available
    cached = crawl_sessions_cache.get(session_id, {})
    session.thread = cached.get('thread')
    session.driver = cached.get('driver')
    session.crawler = cached.get('crawler')

    return session

def cache_session_runtime(session):
    """Cache non-serializable runtime objects (thread, driver, crawler)"""
    crawl_sessions_cache[session.session_id] = {
        'thread': session.thread,
        'driver': session.driver,
        'crawler': session.crawler
    }

# --- CONFIG ---
WAIT_TIME = 5  # Increased for Lit rendering
SCROLL_PAUSE_TIME = 3  # Increased for dynamic content
REQUEST_TIMEOUT = 15
JS_LOAD_TIMEOUT = 40  # Increased for Lit
AJAX_WAIT_TIME = 7  # Increased for Lit

# --- PERSISTENT STORAGE CONFIGURATION ---
def get_storage_path():
    """Get the appropriate storage path for logs and reports"""
    # On Modal, use /data volume; locally use current directory
    if os.path.exists('/data'):
        return '/data'
    return '.'

def get_logs_directory():
    """Get or create the logs directory"""
    storage_path = get_storage_path()
    logs_dir = os.path.join(storage_path, 'crawl_logs')
    os.makedirs(logs_dir, exist_ok=True)
    return logs_dir

def get_timestamped_filename(session_id, base_url, file_type='log'):
    """Generate timestamped filename for session logs/reports"""
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    # Clean URL for filename
    domain = urlparse(base_url).netloc.replace(':', '_').replace('.', '_')
    extension = 'txt' if file_type == 'log' else 'txt'
    return f"{timestamp}_{domain}_{session_id[:8]}.{extension}"

CONSOLE_LOG_FILE = "console_log.txt"  # Temporary log file

def run_crawler_background(session_id):
    """Run crawler in background thread"""
    session = load_session(session_id)
    if not session:
        return

    driver = None
    try:
        session.status = "running"
        session.add_log(f"Starting crawl for {session.base_url}")
        save_session(session)  # Save status update

        # Initialize crawler with session reference
        crawler = Crawler(session=session)
        session.crawler = crawler

        # Open console log file
        with open(CONSOLE_LOG_FILE, 'w', encoding='utf-8') as f:
            f.write(f"CRAWL STARTED: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write("=" * 90 + "\n")

        # Setup driver
        session.add_log("Initializing WebDriver...")
        driver = crawler.setup_driver()
        session.driver = driver  # Store driver in session for stopping
        wait = WebDriverWait(driver, WAIT_TIME)

        # Cache runtime objects and save session state
        cache_session_runtime(session)
        save_session(session)

        # Check if stop was requested
        if session.should_stop:
            session.status = "stopped"
            session.add_log("Crawl stopped by user")
            save_session(session)
            return

        # Parse URL
        parsed_url = urlparse(session.base_url)
        base_domain = parsed_url.netloc

        # Run crawler
        session.add_log(f"Crawling domain: {base_domain}")
        save_session(session)
        crawler.crawl_page(session.base_url, 0, driver, wait, base_domain)

        # Check if stop was requested after crawling
        if session.should_stop:
            session.status = "stopped"
            session.add_log("Crawl stopped by user")
            save_session(session)
            return

        # Generate report
        session.add_log("Generating report...")
        session.report = crawler.generate_report(session.base_url)
        save_session(session)

        # Take screenshot
        session.add_log("Taking screenshot...")
        try:
            driver.get(session.base_url)
            time.sleep(3)
            screenshot = driver.get_screenshot_as_base64()
            session.screenshot = f"data:image/png;base64,{screenshot}"
        except Exception as e:
            session.add_log(f"Screenshot failed: {str(e)}")

        # Compile issues
        session.issues = []

        for link in crawler.broken_links:
            session.issues.append({
                'type': 'Broken Link',
                'description': f"Status: {link['status_code']} - {link.get('text', 'No text')}",
                'url': link['url'],
                'details': f"Found on: {link['found_on_page']}",
                'tag': link.get('tag_name', 'Unknown'),
                'query_based': link.get('is_query_based', False)
            })

        for button in crawler.broken_buttons:
            session.issues.append({
                'type': 'Broken Button',
                'description': f"{button['error']} - '{button['button_text']}'",
                'url': None,
                'details': f"Found on: {button['found_on_page']}",
                'tag': button.get('tag_name', 'Unknown')
            })

        for img in crawler.broken_images:
            session.issues.append({
                'type': 'Broken Image',
                'description': f"Status: {img['status_code']}",
                'url': img['src'],
                'details': f"Found on: {img['found_on_page']}",
                'tag': img.get('tag_name', 'Unknown')
            })

        for error in crawler.js_errors:
            session.issues.append({
                'type': 'JavaScript Error',
                'description': error['message'][:100] + ('...' if len(error['message']) > 100 else ''),
                'url': None,
                'details': f"Page: {error['page']}"
            })

        # Summary
        session.summary = {
            'total_issues': len(session.issues),
            'broken_links': len(crawler.broken_links),
            'broken_buttons': len(crawler.broken_buttons),
            'broken_images': len(crawler.broken_images),
            'js_errors': len(crawler.js_errors),
            'download_links': len(crawler.download_links),
            'upload_elements': len(crawler.upload_elements)
        }

        # Save logs to temporary file
        with open(CONSOLE_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write("\n".join(crawler.console_output) + "\n")

        # Save to persistent storage with timestamp
        try:
            logs_dir = get_logs_directory()

            # Save console logs
            log_filename = get_timestamped_filename(session_id, session.base_url, 'log')
            log_path = os.path.join(logs_dir, log_filename)
            with open(log_path, 'w', encoding='utf-8') as f:
                f.write(f"CRAWL STARTED: {session.created_at.strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write("=" * 90 + "\n")
                f.write("\n".join(crawler.console_output) + "\n")
            session.add_log(f"Logs saved to: {log_filename}")

            # Save detailed report
            report_filename = get_timestamped_filename(session_id, session.base_url, 'report')
            report_path = os.path.join(logs_dir, report_filename)
            with open(report_path, 'w', encoding='utf-8') as f:
                f.write(session.report)
            session.add_log(f"Report saved to: {report_filename}")

            # Store filenames in session for retrieval
            session.log_filename = log_filename
            session.report_filename = report_filename

        except Exception as e:
            session.add_log(f"Warning: Failed to save to persistent storage: {str(e)}")

        session.status = "completed"
        session.progress = 100
        session.completed_at = datetime.now()
        session.add_log("Crawl completed successfully!")
        save_session(session)

    except Exception as e:
        session.status = "error"
        session.error = str(e)
        session.add_log(f"Error: {str(e)}")
        save_session(session)

        if session.crawler:
            session.crawler.log_with_timestamp(f"Crawler error: {str(e)}", "ERROR")
            with open(CONSOLE_LOG_FILE, 'a', encoding='utf-8') as f:
                f.write("\n".join(session.crawler.console_output) + "\n")

    finally:
        if driver:
            try:
                driver.quit()
            except:
                pass
        # Final save to ensure session state is persisted
        try:
            save_session(session)
        except:
            pass

class Crawler:
    def __init__(self, session=None):
        self.session = session  # Reference to CrawlSession for progress updates
        self.visited = set()
        self.checked_links = set()
        self.checked_buttons = set()
        self.checked_images = set()
        self.broken_links = []
        self.broken_buttons = []
        self.broken_images = []
        self.external_links = []
        self.internal_links = []
        self.js_errors = []
        self.crawl_log = []
        self.download_links = []
        self.upload_elements = []
        self.console_output = []
        self.button_statuses = []

    def setup_driver(self):
        """Setup Chrome driver with performance logging for network tab tracking"""
        import os

        options = Options()

        # Explicitly set Chrome binary location for cloud environments (Modal, Docker, etc.)
        if os.path.exists("/usr/bin/google-chrome"):
            options.binary_location = "/usr/bin/google-chrome"

        options.add_argument("--headless")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option('useAutomationExtension', False)
        options.add_argument("--enable-javascript")
        options.add_argument("--disable-web-security")
        options.add_argument("--allow-running-insecure-content")
        options.add_argument("--disable-background-timer-throttling")
        options.add_argument("--disable-renderer-backgrounding")
        options.add_argument("--disable-backgrounding-occluded-windows")
        options.add_argument("--window-size=1200,800")
        options.set_capability('goog:loggingPrefs', {'performance': 'ALL'})

        try:
            # Use pre-installed ChromeDriver if available (Modal/Docker), otherwise use webdriver-manager
            if os.path.exists("/usr/local/bin/chromedriver"):
                service = Service("/usr/local/bin/chromedriver")
            else:
                # Fallback to webdriver-manager for local development
                from webdriver_manager.chrome import ChromeDriverManager
                service = Service(ChromeDriverManager().install())

            driver = webdriver.Chrome(service=service, options=options)
            driver.set_page_load_timeout(JS_LOAD_TIMEOUT)
            driver.implicitly_wait(10)
            driver.execute_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            self.log_with_timestamp("WebDriver initialized successfully")
            return driver
        except Exception as e:
            self.log_with_timestamp(f"Failed to initialize WebDriver: {str(e)}", "ERROR")
            raise

    def log_with_timestamp(self, message, level="INFO"):
        """Log message with timestamp and save to console output"""
        timestamp = datetime.now().strftime("%H:%M:%S")
        formatted_message = f"[{timestamp}] [{level}] {message}"
        print(formatted_message)
        self.console_output.append(formatted_message)
        self.crawl_log.append({
            'timestamp': timestamp,
            'level': level,
            'message': message,
            'formatted': formatted_message
        })

        # Also log to session if available
        if self.session:
            self.session.add_log(f"[{level}] {message}")
        with open(CONSOLE_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(formatted_message + '\n')

    def wait_for_js_load(self, driver, wait):
        """Wait for JavaScript to fully load and execute, with extended wait for Lit"""
        try:
            wait.until(lambda driver: driver.execute_script("return document.readyState") == "complete")
            try:
                wait.until(lambda driver: driver.execute_script("return typeof jQuery === 'undefined' || jQuery.active === 0"))
            except:
                pass
            try:
                driver.execute_script("""if (typeof angular !== 'undefined') {return angular.element(document).injector().get('$http').pendingRequests.length === 0;} return true;""")
            except:
                pass
            # Wait for Lit components to render
            try:
                wait.until(lambda driver: driver.execute_script(
                    """return !document.querySelectorAll(':not(:defined)').length || """
                    """(typeof lit !== 'undefined' || typeof LitElement !== 'undefined')"""
                ))
                self.log_with_timestamp("Lit components rendered")
            except:
                self.log_with_timestamp("Lit rendering wait timeout - continuing", "WARN")
            time.sleep(5)  # Additional wait for Lit rendering
            self.log_with_timestamp("JavaScript and Lit loading complete")
        except TimeoutException:
            self.log_with_timestamp("JavaScript loading timeout - continuing anyway", "WARN")

    def extract_source_line(self, source, line_number):
        """Extract specific line from page source code"""
        try:
            lines = source.splitlines()
            line_index = line_number - 1
            if 0 <= line_index < len(lines):
                return lines[line_index].strip()
            return "Line not found in source"
        except:
            return "Unable to extract source line"

    def check_for_js_errors(self, driver):
        """Check for JavaScript errors in console"""
        try:
            source = driver.page_source
            logs = driver.get_log('browser')
            new_errors = [log for log in logs if log['level'] == 'SEVERE']
            for error in new_errors:
                error_message = error['message']
                error_info = {
                    'message': error_message,
                    'timestamp': error['timestamp'],
                    'page': driver.current_url,
                    'level': error['level'],
                    'source_line': None
                }
                line_match = re.search(r'(\d+):(\d+)', error_message)
                if line_match:
                    line_number = int(line_match.group(1))
                    error_info['source_line'] = self.extract_source_line(source, line_number)
                if error_info not in self.js_errors:
                    self.js_errors.append(error_info)
                    self.log_with_timestamp(f"JS Error detected: {error_message[:100]}...", "ERROR")
        except:
            self.log_with_timestamp("Error checking JS console logs", "ERROR")

    def capture_network_requests(self, driver, action_description=""):
        """Capture network requests from performance logs"""
        try:
            logs = driver.get_log('performance')
            network_logs = []
            for entry in logs:
                message = json.loads(entry['message'])['message']
                if message['method'] in ['Network.requestWillBeSent', 'Network.responseReceived']:
                    params = message['params']
                    request_id = params.get('requestId', '')
                    url = params.get('request', {}).get('url', '') or params.get('response', {}).get('url', '')
                    if not url:
                        continue
                    is_download = False
                    status = None
                    content_type = None
                    content_disposition = None
                    if message['method'] == 'Network.responseReceived':
                        response = params.get('response', {})
                        status = response.get('status')
                        headers = response.get('headers', {})
                        content_type = headers.get('content-type', '').lower()
                        content_disposition = headers.get('content-disposition', '').lower()
                        is_download = 'attachment' in content_disposition or content_type in [
                            'application/pdf', 'application/octet-stream', 'application/zip',
                            'application/x-rar-compressed', 'application/msword',
                            'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                            'application/vnd.ms-excel', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                            'application/vnd.ms-powerpoint', 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
                        ]
                    network_logs.append({
                        'request_id': request_id,
                        'url': url,
                        'method': params.get('request', {}).get('method', ''),
                        'status': status,
                        'content_type': content_type,
                        'content_disposition': content_disposition,
                        'is_download': is_download,
                        'timestamp': entry['timestamp'],
                        'action': action_description
                    })
                    if is_download and url not in [dl['url'] for dl in self.download_links]:
                        self.download_links.append({
                            'url': url,
                            'text': 'Network-triggered download',
                            'found_on_page': driver.current_url,
                            'status': status,
                            'accessible': status and status < 400,
                            'content_type': content_type
                        })
                        self.log_with_timestamp(f"Download detected via network: {url} (Status: {status or 'Pending'}, Type: {content_type or 'Unknown'})")
            for log in network_logs:
                self.log_with_timestamp(
                    f"Network Request [{log['action']}]: {log['method']} {log['url']} "
                    f"(Status: {log['status'] or 'Pending'}, Type: {log['content_type'] or 'Unknown'})"
                )
            return network_logs
        except Exception as e:
            self.log_with_timestamp(f"Error capturing network requests: {e}", "ERROR")
            return []

    def wait_for_ajax_completion(self, driver, wait):
        """Wait for AJAX requests to complete, including Lit updates"""
        try:
            wait.until(lambda driver: driver.execute_script(
                """return (typeof jQuery === 'undefined' || jQuery.active === 0) && """
                """(typeof fetch === 'undefined' || typeof window.fetch.activeRequests === 'undefined' || window.fetch.activeRequests === 0) && """
                """document.readyState === 'complete' && """
                """!document.querySelectorAll(':not(:defined)').length"""
            ))
            self.log_with_timestamp("AJAX and Lit updates completed")
        except TimeoutException:
            self.log_with_timestamp("AJAX/Lit completion timeout - continuing", "WARN")
        except Exception as e:
            self.log_with_timestamp(f"AJAX/Lit wait error: {e}", "WARN")

    def advanced_scroll_with_js_detection(self, driver, wait):
        """Advanced scrolling with JavaScript framework detection, including Lit"""
        self.log_with_timestamp("Starting advanced scrolling with JS detection...")
        frameworks = driver.execute_script(
            """const detected = []; 
            if (typeof jQuery !== 'undefined') detected.push('jQuery'); 
            if (typeof angular !== 'undefined') detected.push('Angular'); 
            if (typeof React !== 'undefined') detected.push('React'); 
            if (typeof Vue !== 'undefined') detected.push('Vue'); 
            if (typeof lit !== 'undefined' || typeof LitElement !== 'undefined') detected.push('Lit'); 
            if (document.querySelector('[ng-app]')) detected.push('Angular'); 
            if (document.querySelector('[data-reactroot]')) detected.push('React'); 
            if (document.querySelector('sl-button, sl-input, sl-card, sl-alert, sl-avatar, sl-badge, sl-checkbox, sl-dialog, sl-menu')) detected.push('Shoelace'); 
            return detected;"""
        )
        if frameworks:
            self.log_with_timestamp(f"Detected JS frameworks: {', '.join(frameworks)}")
            self.crawl_log.append({
                'timestamp': datetime.now().strftime("%H:%M:%S"),
                'level': 'DISCOVERY',
                'message': f"JavaScript frameworks detected on {driver.current_url}: {', '.join(frameworks)}",
                'page_url': driver.current_url,
                'frameworks': frameworks
            })
        
        initial_height = driver.execute_script("return document.body.scrollHeight")
        initial_elements = driver.execute_script("return document.querySelectorAll('a, button, img, sl-button, [is*=\"-\"], [class*=\"button\"]').length")
        self.crawl_log.append({
            'timestamp': datetime.now().strftime("%H:%M:%S"),
            'level': 'SCROLL_START',
            'message': f"Starting scroll on {driver.current_url}",
            'page_url': driver.current_url,
            'initial_height': initial_height,
            'initial_elements': initial_elements
        })
        
        current_position = 0
        scroll_increment = 400
        no_change_count = 0
        max_scrolls = 100
        scroll_count = 0
        
        while scroll_count < max_scrolls:
            driver.execute_script(f"window.scrollTo(0, {current_position});")
            current_position += scroll_increment
            scroll_count += 1
            time.sleep(SCROLL_PAUSE_TIME)
            if 'Lit' in frameworks:
                self.wait_for_ajax_completion(driver, wait)
            new_height = driver.execute_script("return document.body.scrollHeight")
            new_elements = driver.execute_script("return document.querySelectorAll('a, button, img, sl-button, [is*=\"-\"], [class*=\"button\"]').length")
            at_bottom = driver.execute_script(
                """return (window.innerHeight + window.scrollY) >= document.body.scrollHeight - 100;"""
            )
            if new_height > initial_height or new_elements > initial_elements:
                dynamic_message = f"Dynamic content loaded: Height {initial_height}→{new_height}, Elements {initial_elements}→{new_elements}"
                self.log_with_timestamp(dynamic_message)
                self.crawl_log.append({
                    'timestamp': datetime.now().strftime("%H:%M:%S"),
                    'level': 'DYNAMIC_CONTENT',
                    'message': dynamic_message,
                    'page_url': driver.current_url,
                    'scroll_position': current_position,
                    'height_change': new_height - initial_height,
                    'element_change': new_elements - initial_elements
                })
                initial_height = new_height
                initial_elements = new_elements
                no_change_count = 0
            else:
                no_change_count += 1
            if at_bottom and no_change_count > 3:
                break
            if no_change_count > 10:
                self.log_with_timestamp("No new content detected for multiple scrolls, stopping", "WARN")
                break
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(SCROLL_PAUSE_TIME)
        self.wait_for_ajax_completion(driver, wait)
        driver.execute_script("window.scrollTo(0, 0);")
        time.sleep(SCROLL_PAUSE_TIME)
        final_message = f"Advanced scrolling completed: {scroll_count} scrolls, final height: {new_height}"
        self.log_with_timestamp(final_message)
        self.crawl_log.append({
            'timestamp': datetime.now().strftime("%H:%M:%S"),
            'level': 'SCROLL_COMPLETE',
            'message': final_message,
            'page_url': driver.current_url,
            'total_scrolls': scroll_count,
            'final_height': new_height,
            'final_elements': new_elements
        })

    def check_image(self, img_url, current_url):
        """Check if an image is broken by verifying HTTP status"""
        if img_url in self.checked_images:
            self.log_with_timestamp(f"Skipping image check for {img_url}: Already checked", "INFO")
            return True, "Already checked", "image"
        self.checked_images.add(img_url)
        try:
            headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
            response = requests.head(img_url, allow_redirects=True, timeout=REQUEST_TIMEOUT, headers=headers)
            if response.status_code >= 400 or response.status_code == 405:
                response = requests.get(img_url, allow_redirects=True, timeout=REQUEST_TIMEOUT, headers=headers)
            is_working = response.status_code < 400
            return is_working, response.status_code, "image"
        except requests.exceptions.Timeout:
            return False, "TIMEOUT", "image"
        except requests.exceptions.ConnectionError:
            return False, "CONNECTION_ERROR", "image"
        except requests.exceptions.SSLError:
            return False, "SSL_ERROR", "image"
        except requests.exceptions.RequestException as e:
            return False, str(e), "image"

    def check_link_accessibility(self, link_url, link_type="unknown", current_url=None, link_text=None):
        """Check if a link is accessible via HTTP request and detect if it's a download"""
        if link_url in self.checked_links:
            self.log_with_timestamp(f"Skipping link check for {link_url}: Already checked", "INFO")
            return True, "Already checked", link_type, False
        self.checked_links.add(link_url)
        try:
            headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
            response = requests.head(link_url, allow_redirects=True, timeout=REQUEST_TIMEOUT, headers=headers)
            if response.status_code >= 400 or response.status_code == 405:
                response = requests.get(link_url, allow_redirects=True, timeout=REQUEST_TIMEOUT, headers=headers)
            is_accessible = response.status_code < 400
            content_type = response.headers.get('content-type', '').lower()
            content_disposition = response.headers.get('content-disposition', '').lower()
            is_download = 'attachment' in content_disposition or content_type in [
                'application/pdf', 'application/octet-stream', 'application/zip',
                'application/x-rar-compressed', 'application/msword',
                'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                'application/vnd.ms-excel', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                'application/vnd.ms-powerpoint', 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
            ]
            if is_download and link_url not in [dl['url'] for dl in self.download_links]:
                self.download_links.append({
                    'url': link_url,
                    'text': link_text or 'Link-triggered download',
                    'found_on_page': current_url or 'Unknown',
                    'status': response.status_code,
                    'accessible': is_accessible,
                    'content_type': content_type
                })
                self.log_with_timestamp(f"Download detected via link: {link_url} (Status: {response.status_code}, Type: {content_type})")
            self.log_with_timestamp(
                f"Link {link_url} - Status: {response.status_code} "
                f"{'(Accessible)' if is_accessible else '(Inaccessible)'} {'(Download)' if is_download else ''}"
            )
            return is_accessible, response.status_code, link_type, is_download
        except requests.exceptions.Timeout:
            self.log_with_timestamp(f"Link {link_url} - Error: TIMEOUT", "ERROR")
            return False, "TIMEOUT", link_type, False
        except requests.exceptions.ConnectionError:
            self.log_with_timestamp(f"Link {link_url} - Error: CONNECTION_ERROR", "ERROR")
            return False, "CONNECTION_ERROR", link_type, False
        except requests.exceptions.SSLError:
            self.log_with_timestamp(f"Link {link_url} - Error: SSL_ERROR", "ERROR")
            return False, "SSL_ERROR", link_type, False
        except requests.exceptions.RequestException as e:
            self.log_with_timestamp(f"Link {link_url} - Error: {str(e)}", "ERROR")
            return False, str(e), link_type, False

    def collect_all_elements_with_js(self, driver, wait):
        """Enhanced element collection for JavaScript-heavy sites, including Lit and Shadow DOM"""
        self.log_with_timestamp("Collecting elements with JavaScript and Shadow DOM support...")
        self.wait_for_js_load(driver, wait)
        links_data = []
        buttons_data = []
        images_data = []
        
        # Enhanced JavaScript to query elements including those in Shadow DOM with better query detection
        try:
            shadow_elements_script = """
            function getAllElements(selector) {
                let results = [];
                // Query light DOM
                document.querySelectorAll(selector).forEach(el => results.push(el));
                
                // Query Shadow DOM recursively
                const walkShadowRoots = (root) => {
                    root.querySelectorAll(selector).forEach(el => results.push(el));
                    root.querySelectorAll('*').forEach(el => {
                        if (el.shadowRoot) {
                            walkShadowRoots(el.shadowRoot);
                        }
                    });
                };
                
                document.querySelectorAll('*').forEach(el => {
                    if (el.shadowRoot) {
                        walkShadowRoots(el.shadowRoot);
                    }
                });
                
                return results.map(el => ({
                    href: el.getAttribute('href') || el.getAttribute('data-href') || 
                          (el.getAttribute('onclick') && el.getAttribute('onclick').match(/(window\\.location|href)[^']*'([^']+)'/)?.[2]) || '',
                    text: el.textContent.trim() || el.getAttribute('title') || el.getAttribute('aria-label') || 'No text',
                    outerHTML: el.outerHTML.trim(),
                    isVisible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
                    tagName: el.tagName,
                    hasQuery: (el.getAttribute('href') || '').startsWith('?') || 
                             (el.getAttribute('onclick') || '').includes('?') ||
                             (el.getAttribute('data-href') || '').startsWith('?')
                }));
            }
            
            // Special handling for sl-button elements
            function getSlButtonElements() {
                let results = [];
                const walkShadowRootsForSlButtons = (root) => {
                    root.querySelectorAll('sl-button').forEach(el => {
                        // Check if sl-button has href attribute or click behavior
                        const href = el.getAttribute('href');
                        const hasHref = href && (href.startsWith('http') || href.startsWith('/') || href.startsWith('?'));
                        const hasClickHandler = el.onclick || el.getAttribute('onclick');
                        
                        if (hasHref || hasClickHandler) {
                            results.push({
                                href: href || '',
                                text: el.textContent.trim() || el.getAttribute('title') || el.getAttribute('aria-label') || 'No text',
                                outerHTML: el.outerHTML.trim(),
                                isVisible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
                                tagName: 'SL-BUTTON',
                                hasQuery: (href || '').startsWith('?')
                            });
                        }
                    });
                    
                    root.querySelectorAll('*').forEach(el => {
                        if (el.shadowRoot) {
                            walkShadowRootsForSlButtons(el.shadowRoot);
                        }
                    });
                };
                
                // Check light DOM
                walkShadowRootsForSlButtons(document);
                
                // Check all shadow roots
                document.querySelectorAll('*').forEach(el => {
                    if (el.shadowRoot) {
                        walkShadowRootsForSlButtons(el.shadowRoot);
                    }
                });
                
                return results;
            }
            
            const standardLinks = getAllElements('a[href], [onclick*="location"], [data-href]');
            const slButtons = getSlButtonElements();
            
            return {
                links: [...standardLinks, ...slButtons],
                buttons: getAllElements('button, input[type="button"], input[type="submit"], [role="button"], [onclick]'),
                images: getAllElements('img[src]')
            };
            """
            elements = driver.execute_script(shadow_elements_script)
            
            # Process links
            for idx, link in enumerate(elements['links'], 1):
                try:
                    href = link['href']
                    if not href:
                        continue
                    if href.startswith('http') or href.startswith('?') or href.startswith('/'):
                        full_url = urljoin(driver.current_url, href)
                    else:
                        full_url = urljoin(driver.current_url, href)
                    link_data = {
                        'index': idx,
                        'url': full_url,
                        'text': link['text'],
                        'visible': link['isVisible'],
                        'outer_html': link['outerHTML'],
                        'is_query_based': link['hasQuery'],
                        'tag_name': link['tagName']
                    }
                    is_accessible, status, _, _ = self.check_link_accessibility(full_url, '', driver.current_url, link_data['text'])
                    link_data['accessible'] = is_accessible
                    link_data['status'] = status
                    links_data.append(link_data)
                    self.log_with_timestamp(f"Collected link {idx}: {full_url} (Text: {link['text']}, Query-based: {link['hasQuery']})")
                except Exception as e:
                    self.log_with_timestamp(f"Error processing link {idx}: {str(e)}", "ERROR")
                    continue
            
            # Process buttons
            for idx, button in enumerate(elements['buttons'], 1):
                try:
                    buttons_data.append({
                        'index': idx,
                        'text': button['text'],
                        'onclick': button.get('onclick', '') or '',
                        'visible': button['isVisible'],
                        'enabled': True,  # Cannot reliably check enabled state via JS
                        'aria-expanded': button.get('aria-expanded', None),
                        'outer_html': button['outerHTML'],
                        'tag_name': button['tagName']
                    })
                    self.log_with_timestamp(
                        f"Button {idx}: {buttons_data[-1]['text']} "
                        f"({'Visible' if buttons_data[-1]['visible'] else 'Hidden'}, "
                        f"ARIA-Expanded: {buttons_data[-1]['aria-expanded'] or 'N/A'})"
                    )
                except Exception as e:
                    self.log_with_timestamp(f"Error processing button {idx}: {str(e)}", "ERROR")
                    continue
            
            # Process images
            for idx, img in enumerate(elements['images'], 1):
                try:
                    src = img['href']  # Using href as src from script
                    if src:
                        full_url = urljoin(driver.current_url, src)
                        images_data.append({
                            'index': idx,
                            'src': full_url,
                            'alt': img.get('alt', ''),
                            'role': img.get('role', '') or '',
                            'aria-hidden': img.get('aria-hidden', '') or '',
                            'visible': img['isVisible'],
                            'outer_html': img['outerHTML'],
                            'tag_name': img['tagName']
                        })
                        self.log_with_timestamp(f"Collected image {idx}: {full_url}")
                except Exception as e:
                    self.log_with_timestamp(f"Error processing image {idx}: {str(e)}", "ERROR")
                    continue
            
        except Exception as e:
            self.log_with_timestamp(f"Error collecting elements with JS: {e}", "ERROR")
            # Fallback to standard Selenium selectors
            try:
                all_links = driver.find_elements(By.CSS_SELECTOR, "a[href], sl-button[href], [onclick*='location'], [data-href], [is*='-'][href]")
                for idx, link in enumerate(all_links, 1):
                    try:
                        href = link.get_attribute("href") or link.get_attribute("data-href") or link.get_attribute("onclick")
                        if href and (href.startswith('http') or href.startswith('?') or href.startswith('/')):
                            full_url = urljoin(driver.current_url, href)
                        else:
                            full_url = urljoin(driver.current_url, href)
                        link_data = {
                            'index': idx,
                            'url': full_url,
                            'text': link.text.strip() or link.get_attribute('title') or 'No text',
                            'visible': link.is_displayed(),
                            'outer_html': link.get_attribute('outerHTML').strip(),
                            'is_query_based': href.startswith('?'),
                            'tag_name': link.tag_name
                        }
                        is_accessible, status, _, _ = self.check_link_accessibility(full_url, '', driver.current_url, link_data['text'])
                        link_data['accessible'] = is_accessible
                        link_data['status'] = status
                        links_data.append(link_data)
                    except:
                        continue
            except Exception as e:
                self.log_with_timestamp(f"Error collecting fallback links: {e}", "ERROR")
            
            try:
                all_buttons = driver.find_elements(By.CSS_SELECTOR, "button, sl-button:not([href]), input[type='button'], input[type='submit'], [role='button'], [onclick], [aria-expanded], [is*='-'][role='button'], [class*='button']")
                for idx, button in enumerate(all_buttons, 1):
                    try:
                        buttons_data.append({
                            'index': idx,
                            'text': button.text.strip() or button.get_attribute('value') or button.get_attribute('title') or 'Unnamed Button',
                            'onclick': button.get_attribute('onclick') or '',
                            'visible': button.is_displayed(),
                            'enabled': button.is_enabled(),
                            'aria-expanded': button.get_attribute('aria-expanded') or None,
                            'outer_html': button.get_attribute('outerHTML').strip(),
                            'tag_name': button.tag_name
                        })
                        self.log_with_timestamp(
                            f"Button {idx}: {buttons_data[-1]['text']} "
                            f"({'Visible' if buttons_data[-1]['visible'] else 'Hidden'}, "
                            f"{'Enabled' if buttons_data[-1]['enabled'] else 'Disabled'}, "
                            f"ARIA-Expanded: {buttons_data[-1]['aria-expanded'] or 'N/A'})"
                        )
                    except:
                        continue
            except Exception as e:
                self.log_with_timestamp(f"Error collecting fallback buttons: {e}", "ERROR")
            
            try:
                all_images = driver.find_elements(By.CSS_SELECTOR, "img[src], [is*='-'][src]")
                for idx, img in enumerate(all_images, 1):
                    try:
                        src = img.get_attribute("src")
                        if src:
                            full_url = urljoin(driver.current_url, src)
                            images_data.append({
                                'index': idx,
                                'src': full_url,
                                'alt': img.get_attribute('alt') or '',
                                'role': img.get_attribute('role') or '',
                                'aria-hidden': img.get_attribute('aria-hidden') or '',
                                'visible': img.is_displayed(),
                                'outer_html': img.get_attribute('outerHTML').strip(),
                                'tag_name': img.tag_name
                            })
                    except:
                        continue
            except Exception as e:
                self.log_with_timestamp(f"Error collecting fallback images: {e}", "ERROR")
        
        try:
            file_inputs = driver.find_elements(By.CSS_SELECTOR, "input[type='file'], sl-input[type='file'], [is*='-'][type='file']")
            for idx, fi in enumerate(file_inputs, 1):
                upload_data = {
                    'index': idx,
                    'id': fi.get_attribute('id') or 'No ID',
                    'name': fi.get_attribute('name') or 'No Name',
                    'visible': fi.is_displayed(),
                    'enabled': fi.is_enabled(),
                    'outer_html': fi.get_attribute('outerHTML').strip(),
                    'found_on_page': driver.current_url
                }
                if upload_data not in self.upload_elements:
                    self.upload_elements.append(upload_data)
                    self.log_with_timestamp(
                        f"Upload input {idx}: {upload_data['id']} "
                        f"({'Visible' if upload_data['visible'] else 'Hidden'}, "
                        f"{'Enabled' if upload_data['enabled'] else 'Disabled'})"
                    )
        except Exception as e:
            self.log_with_timestamp(f"Error collecting upload elements: {e}", "ERROR")
        
        self.log_with_timestamp(
            f"JS-Enhanced collection: {len(links_data)} links, {len(buttons_data)} buttons, "
            f"{len(images_data)} images, {len(self.upload_elements)} uploads"
        )
        return links_data, buttons_data, images_data

    def categorize_link(self, url, current_url, base_domain):
        """Categorize links with special handling for query-based links"""
        try:
            parsed_url = urlparse(url)
            if not parsed_url.scheme:
                return "relative"
            if parsed_url.query and not parsed_url.path:
                return "query-based"
            if parsed_url.netloc == base_domain:
                return "internal"
            elif parsed_url.netloc.endswith(f".{base_domain}"):
                return "subdomain"
            else:
                return "external"
        except:
            return "unknown"

    def test_collected_links(self, links_data, current_url, base_domain):
        """Test links with enhanced reporting and accessibility checks"""
        self.log_with_timestamp(f"Testing {len(links_data)} links with JS support...")
        internal_working = []
        self.crawl_log.append({
            'timestamp': datetime.now().strftime("%H:%M:%S"),
            'level': 'LINK_TESTING_START',
            'message': f"Starting to test {len(links_data)} links on {current_url}",
            'page_url': current_url,
            'total_links': len(links_data)
        })
        for link_data in links_data:
            idx = link_data['index']
            full_url = link_data['url']
            text = link_data['text']
            visible = link_data.get('visible', True)
            outer_html = link_data.get('outer_html', 'Unknown')
            is_query_based = link_data.get('is_query_based', False)
            tag_name = link_data.get('tag_name', 'Unknown')
            
            # Determine link type
            link_type = "query-based" if is_query_based else self.categorize_link(full_url, current_url, base_domain)
            
            is_accessible, code, link_type, is_download = self.check_link_accessibility(full_url, link_type, current_url, text)
            visibility_icon = "👁️" if visible else "🔍"
            status_icon = "✅" if is_accessible else "❌"
            type_icons = {
                "internal": "🏠", "external": "🌐", "subdomain": "🏘️", 
                "relative": "📁", "query-based": "🔎", "unknown": "❓"
            }
            type_icon = type_icons.get(link_type, "❓")
            tag_icon = "🔗" if tag_name == "A" else "🅱️" if tag_name == "SL-BUTTON" else "❓"
            
            link_log_entry = {
                'timestamp': datetime.now().strftime("%H:%M:%S"),
                'level': 'LINK_TEST',
                'page_url': current_url,
                'link_index': idx,
                'link_url': full_url,
                'link_text': text,
                'link_type': link_type,
                'visible': visible,
                'status_code': code,
                'accessible': is_accessible,
                'is_download': is_download,
                'already_checked': code == "Already checked",
                'outer_html': outer_html,
                'tag_name': tag_name,
                'is_query_based': is_query_based
            }
            
            if code == "Already checked":
                self.log_with_timestamp(f"Skipping link {idx}: {full_url} (Reason: Already checked)", "INFO")
                print(f"    [Link {idx:2d}] [{link_type:9s}] {type_icon} {tag_icon} ⏭️  SKIPPED (already checked)")
                link_log_entry['message'] = f"Link skipped (already checked): {full_url}"
                if link_type in ["internal", "subdomain", "query-based"] and not is_download:
                    internal_working.append(full_url)
            else:
                print(f"    [Link {idx:2d}] [{link_type:9s}] {type_icon} {tag_icon} {visibility_icon} {status_icon} {code}")
                print(f"               URL: {full_url}")
                print(f"               Text: '{text}'")
                print(f"               Tag: {tag_name}")
                if is_query_based:
                    print(f"               Query-based: Yes")
                print(f"               Code: {outer_html}")
                link_log_entry['message'] = f"Link tested: {full_url} -> {code} ({'Accessible' if is_accessible else 'Inaccessible'})"
                link_info = {
                    'url': full_url,
                    'text': text,
                    'found_on_page': current_url,
                    'status_code': code,
                    'type': link_type,
                    'visible': visible,
                    'line_info': f"Found on page: {current_url} at link index {idx}",
                    'outer_html': outer_html,
                    'accessible': is_accessible,
                    'tag_name': tag_name,
                    'is_query_based': is_query_based
                }
                if link_type == "external":
                    self.external_links.append(link_info)
                elif link_type in ["internal", "subdomain", "query-based"]:
                    self.internal_links.append(link_info)
                if not is_accessible:
                    self.broken_links.append(link_info)
                elif link_type in ["internal", "subdomain", "query-based"] and not is_download:
                    internal_working.append(full_url)
            self.crawl_log.append(link_log_entry)
        self.crawl_log.append({
            'timestamp': datetime.now().strftime("%H:%M:%S"),
            'level': 'LINK_TESTING_COMPLETE',
            'message': f"Completed testing {len(links_data)} links on {current_url}",
            'page_url': current_url,
            'internal_working_found': len(internal_working)
        })
        return internal_working

    def test_collected_images(self, images_data, current_url):
        """Test images for broken links"""
        self.log_with_timestamp(f"Testing {len(images_data)} images...")
        self.crawl_log.append({
            'timestamp': datetime.now().strftime("%H:%M:%S"),
            'level': 'IMAGE_TESTING_START',
            'message': f"Starting to test {len(images_data)} images on {current_url}",
            'page_url': current_url,
            'total_images': len(images_data)
        })
        for img_data in images_data:
            idx = img_data['index']
            src = img_data['src']
            alt = img_data['alt']
            visible = img_data.get('visible', True)
            outer_html = img_data.get('outer_html', 'Unknown')
            tag_name = img_data.get('tag_name', 'Unknown')
            ok, code, _ = self.check_image(src, current_url)
            visibility_icon = "👁️" if visible else "🔍"
            status_icon = "✅" if ok else "❌"
            image_log_entry = {
                'timestamp': datetime.now().strftime("%H:%M:%S"),
                'level': 'IMAGE_TEST',
                'page_url': current_url,
                'image_index': idx,
                'image_src': src,
                'alt_text': alt,
                'visible': visible,
                'status_code': code,
                'working': ok,
                'outer_html': outer_html,
                'tag_name': tag_name
            }
            if code == "Already checked":
                self.log_with_timestamp(f"Skipping image {idx}: {src} (Reason: Already checked)", "INFO")
                print(f"    [Image {idx:2d}] ⏭️  SKIPPED (already checked)")
                print(f"               SRC: {src}")
                image_log_entry['message'] = f"Image skipped (already checked): {src}"
            else:
                print(f"    [Image {idx:2d}] {visibility_icon} {status_icon} Status: {code}")
                print(f"               SRC: {src}")
                print(f"               Alt: '{alt}'")
                print(f"               Tag: {tag_name}")
                print(f"               Code: {outer_html}")
                image_log_entry['message'] = f"Image tested: {src} -> {code} ({'Working' if ok else 'Broken'})"
                image_info = {
                    'src': src,
                    'alt': alt,
                    'found_on_page': current_url,
                    'status_code': code,
                    'visible': visible,
                    'line_info': f"Found on page: {current_url} at image index {idx}",
                    'outer_html': outer_html,
                    'tag_name': tag_name
                }
                if not ok:
                    self.broken_images.append(image_info)
            self.crawl_log.append(image_log_entry)
        self.crawl_log.append({
            'timestamp': datetime.now().strftime("%H:%M:%S"),
            'level': 'IMAGE_TESTING_COMPLETE',
            'message': f"Completed testing {len(images_data)} images on {current_url}",
            'page_url': current_url,
            'broken_images': len(self.broken_images)
        })

    def create_button_signature(self, button_data, current_url):
        """Create unique signature for button, excluding URL to avoid re-testing identical buttons across pages"""
        text = button_data.get('text', '').strip()
        onclick = button_data.get('onclick', '').strip()
        signature = f"{text}|{onclick}"
        return signature

    def get_page_content_hash(self, driver):
        """Calculate hash of page content, including Shadow DOM"""
        try:
            content = driver.execute_script("""
                let content = document.body.innerHTML;
                document.querySelectorAll('*').forEach(el => {
                    if (el.shadowRoot) {
                        content += el.shadowRoot.innerHTML;
                    }
                });
                return content;
            """)
            return hashlib.md5(content.encode('utf-8')).hexdigest()
        except:
            return None

    def test_collected_buttons_js(self, driver, buttons_data, current_url, wait):
        """Test buttons with enhanced functionality detection for clicks, toggles, and subtle effects"""
        self.log_with_timestamp(f"Testing {len(buttons_data)} buttons with advanced functionality detection...")
        buttons_tested = 0
        buttons_skipped = 0
        source = driver.page_source

        # Create a mapping of button signatures to their data
        button_signature_map = {}
        for button_data in buttons_data:
            signature = self.create_button_signature(button_data, current_url)
            button_signature_map[signature] = button_data

        for button_data in buttons_data:
            idx = button_data['index']
            text = button_data['text']
            onclick = button_data.get('onclick', '')
            visible = button_data.get('visible', True)
            enabled = button_data.get('enabled', True)
            outer_html = button_data.get('outer_html', 'Unknown')
            aria_expanded = button_data.get('aria-expanded')
            tag_name = button_data.get('tag_name', 'Unknown')
            button_signature = self.create_button_signature(button_data, current_url)

            if button_signature in self.checked_buttons:
                buttons_skipped += 1
                self.log_with_timestamp(f"Skipping button {idx}: {text} (Reason: Already checked)", "INFO")
                print(f"    [Button {idx:2d}] ⏭️  SKIPPED (already checked)")
                print(f"                Text: '{text}'")
                continue

            self.checked_buttons.add(button_signature)
            buttons_tested += 1
            visibility_icon = "👁️" if visible else "🔍"
            enabled_icon = "🔓" if enabled else "🔒"
            tag_icon = "🔘" if tag_name == "BUTTON" else "🅱️" if tag_name == "SL-BUTTON" else "📋" if tag_name == "SUMMARY" else "❓"

            button_status = {
                'index': idx,
                'text': text,
                'visible': visible,
                'enabled': enabled,
                'aria-expanded': aria_expanded,
                'found_on_page': current_url,
                'outer_html': outer_html,
                'network_requests': [],
                'tag_name': tag_name,
                'signature': button_signature,
                'action': None,
                'functional': False
            }

            try:
                # Skip summary elements (toggle buttons, not regular buttons)
                if tag_name == "SUMMARY":
                    print(f"    [Button {idx:2d}] {tag_icon} {visibility_icon} {enabled_icon} 🔽 TOGGLE BUTTON (skipping click test)")
                    print(f"                Text: '{text}'")
                    print(f"                Tag: {tag_name}")
                    button_status['action'] = "Toggle button (skipped)"
                    self.button_statuses.append(button_status)
                    continue

                # Find button with enhanced strategies
                button_element = None
                max_find_attempts = 3
                find_attempt = 0

                while find_attempt < max_find_attempts and not button_element:
                    find_attempt += 1
                    try:
                        # Strategy 1: Find by text content (case insensitive)
                        buttons = driver.find_elements(By.XPATH, f"//*[contains(translate(text(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{text.lower()}')]")
                        for btn in buttons:
                            if btn.text.strip().lower() == text.lower():
                                button_element = btn
                                break
                    except:
                        pass

                    # Strategy 2: Find by outer HTML snippet
                    if not button_element and outer_html != 'Unknown':
                        try:
                            html_snippet = outer_html[:100]
                            buttons = driver.find_elements(By.XPATH, f"//*[contains(., '{html_snippet}')]")
                            if buttons:
                                button_element = buttons[0]
                        except:
                            pass

                    # Strategy 3: Find by tag and attributes
                    if not button_element:
                        try:
                            selector = "button, sl-button, [role='button'], [is*='-'][role='button']"
                            buttons = driver.find_elements(By.CSS_SELECTOR, selector)
                            for btn in buttons:
                                if btn.text.strip() == text or btn.get_attribute('outerHTML').strip() == outer_html:
                                    button_element = btn
                                    break
                        except:
                            pass

                    # Strategy 4: Shadow DOM query
                    if not button_element:
                        try:
                            button_element = driver.execute_script("""
                                function findInShadow(selector, text) {
                                    let result = null;
                                    const walkShadowRoots = (root) => {
                                        root.querySelectorAll(selector).forEach(el => {
                                            if (el.textContent.trim().toLowerCase() === text.toLowerCase()) {
                                                result = el;
                                            }
                                        });
                                        root.querySelectorAll('*').forEach(el => {
                                            if (el.shadowRoot) {
                                                walkShadowRoots(el.shadowRoot);
                                            }
                                        });
                                    };
                                    walkShadowRoots(document);
                                    return result;
                                }
                                return findInShadow('button, sl-button, [role="button"]', arguments[0]);
                            """, text)
                        except:
                            pass

                    time.sleep(0.5)  # Brief pause for dynamic rendering

                if not button_element:
                    print(f"    [Button {idx:2d}] ❌ MISSING - Button not found after {max_find_attempts} attempts")
                    print(f"                Text: '{text}'")
                    print(f"                Tag: {tag_name}")
                    print(f"                Code: {outer_html}")
                    self.broken_buttons.append({
                        'button_text': text,
                        'found_on_page': current_url,
                        'error': 'Button element not found',
                        'onclick': onclick,
                        'signature': button_signature,
                        'line_info': f"Found on page: {current_url} at button index {idx}",
                        'outer_html': outer_html,
                        'tag_name': tag_name
                    })
                    button_status['error'] = 'Button element not found'
                    self.button_statuses.append(button_status)
                    continue

                if not enabled:
                    self.log_with_timestamp(f"Skipping button {idx}: {text} (Reason: Disabled)", "INFO")
                    print(f"    [Button {idx:2d}] 🔒 DISABLED")
                    print(f"                Text: '{text}'")
                    print(f"                Tag: {tag_name}")
                    print(f"                Code: {outer_html}")
                    button_status['error'] = 'Button disabled'
                    self.button_statuses.append(button_status)
                    continue

                if not visible:
                    self.log_with_timestamp(f"Skipping button {idx}: {text} (Reason: Hidden)", "INFO")
                    print(f"    [Button {idx:2d}] 🔍 HIDDEN")
                    print(f"                Text: '{text}'")
                    print(f"                Tag: {tag_name}")
                    print(f"                Code: {outer_html}")
                    button_status['error'] = 'Button hidden'
                    self.button_statuses.append(button_status)
                    continue

                is_toggle = aria_expanded is not None
                current_page_url = driver.current_url
                pre_click_hash = self.get_page_content_hash(driver)
                pre_click_aria_expanded = button_element.get_attribute('aria-expanded') if is_toggle else None
                pre_click_errors = driver.get_log('browser')
                pre_click_network = self.capture_network_requests(driver, f"Pre-click for button {idx}")

                # Check for associated content (e.g., dropdown, modal) for toggle buttons
                associated_content_visible = False
                associated_content_selector = None
                if is_toggle:
                    try:
                        associated_content_selector = driver.execute_script("""
                            const button = arguments[0];
                            const id = button.getAttribute('aria-controls') || button.getAttribute('for');
                            if (id) {
                                const element = document.getElementById(id);
                                if (element) {
                                    return `#${id}`;
                                }
                            }
                            // Check for nearby elements (e.g., next sibling or parent with dropdown)
                            let parent = button.parentElement;
                            while (parent) {
                                const dropdown = parent.querySelector('.dropdown, [role="menu"], [role="dialog"], .collapse, .accordion');
                                if (dropdown) {
                                    return `.${dropdown.className.split(' ').join('.')}`;
                                }
                                parent = parent.parentElement;
                            }
                            return null;
                        """, button_element)
                        if associated_content_selector:
                            associated_content = driver.find_element(By.CSS_SELECTOR, associated_content_selector)
                            associated_content_visible = associated_content.is_displayed()
                    except:
                        pass

                # Attempt to click with retries
                max_click_attempts = 3
                click_attempt = 0
                click_successful = False
                click_error = None

                while click_attempt < max_click_attempts and not click_successful:
                    click_attempt += 1
                    try:
                        driver.execute_script("arguments[0].scrollIntoView({behavior: 'smooth', block: 'center'});", button_element)
                        time.sleep(0.5)
                        ActionChains(driver).move_to_element(button_element).click().perform()
                        click_successful = True
                    except (ElementClickInterceptedException, ElementNotInteractableException) as e:
                        self.log_with_timestamp(f"Click attempt {click_attempt} failed for button {idx}: {str(e)}", "WARN")
                        try:
                            driver.execute_script("arguments[0].click();", button_element)
                            click_successful = True
                        except Exception as js_error:
                            self.log_with_timestamp(f"JS click attempt {click_attempt} failed for button {idx}: {str(js_error)}", "WARN")
                            click_error = str(js_error)
                        time.sleep(1)

                if not click_successful:
                    print(f"    [Button {idx:2d}] ❌ FAILED - All click attempts failed: {click_error or 'Unknown error'}")
                    print(f"                Text: '{text}'")
                    print(f"                Tag: {tag_name}")
                    print(f"                Code: {outer_html}")
                    self.broken_buttons.append({
                        'button_text': text,
                        'found_on_page': current_url,
                        'error': f"All click attempts failed: {click_error or 'Unknown error'}",
                        'onclick': onclick,
                        'signature': button_signature,
                        'line_info': f"Found on page: {current_url} at button index {idx}",
                        'outer_html': outer_html,
                        'tag_name': tag_name
                    })
                    button_status['error'] = f"All click attempts failed: {click_error or 'Unknown error'}"
                    self.button_statuses.append(button_status)
                    continue

                time.sleep(AJAX_WAIT_TIME)
                self.wait_for_ajax_completion(driver, wait)
                post_click_network = self.capture_network_requests(driver, f"Post-click for button {idx}")
                new_requests = [req for req in post_click_network if req not in pre_click_network]
                button_status['network_requests'] = new_requests

                for req in new_requests:
                    print(f"    [Button {idx:2d}] 🌐 Network Request: {req['method']} {req['url']}")
                    print(f"                Status: {req['status'] or 'Pending'}")
                    print(f"                Type: {req['content_type'] or 'Unknown'}")
                    if req['is_download']:
                        print(f"                Download: True")

                # Enhanced change detection with MutationObserver
                changes_detected = False
                try:
                    changes_detected = driver.execute_script("""
                        let changes = [];
                        let observer = new MutationObserver((mutations) => {
                            mutations.forEach((mutation) => {
                                if (mutation.type === 'attributes' || mutation.type === 'childList') {
                                    changes.push(mutation);
                                }
                            });
                        });
                        observer.observe(document.body, {
                            attributes: true,
                            childList: true,
                            subtree: true,
                            attributeFilter: ['class', 'style', 'aria-expanded', 'hidden', 'data-*']
                        });
                        setTimeout(() => observer.disconnect(), 1000);
                        return changes.length > 0;
                    """)
                except:
                    pass

                # Check content hash for structural changes
                post_click_hash = self.get_page_content_hash(driver)
                content_changed = pre_click_hash != post_click_hash if pre_click_hash and post_click_hash else False

                # Check for toggle-specific changes
                toggle_changed = False
                post_click_aria_expanded = None
                post_click_associated_content_visible = False
                if is_toggle:
                    try:
                        post_click_aria_expanded = button_element.get_attribute('aria-expanded')
                        toggle_changed = pre_click_aria_expanded != post_click_aria_expanded
                    except:
                        pass
                    if associated_content_selector:
                        try:
                            associated_content = driver.find_element(By.CSS_SELECTOR, associated_content_selector)
                            post_click_associated_content_visible = associated_content.is_displayed()
                            toggle_changed = toggle_changed or (associated_content_visible != post_click_associated_content_visible)
                        except:
                            pass

                # Check for custom events or framework-specific changes (e.g., Lit properties)
                framework_changes = False
                try:
                    framework_changes = driver.execute_script("""
                        const button = arguments[0];
                        let changes = false;
                        // Check for Lit-specific changes
                        if (typeof LitElement !== 'undefined') {
                            const host = button.getRootNode().host || button;
                            if (host && host.updateComplete) {
                                changes = true; // Assume update occurred if component is Lit-based
                            }
                        }
                        // Check for custom events
                        let eventFired = false;
                        const events = ['click', 'change', 'toggle', 'update'];
                        events.forEach(event => {
                            const listener = () => { eventFired = true; };
                            button.addEventListener(event, listener);
                            button.dispatchEvent(new Event(event));
                            button.removeEventListener(event, listener);
                        });
                        return changes || eventFired;
                    """, button_element)
                except:
                    pass

                # Check for JavaScript errors
                post_click_errors = driver.get_log('browser')
                new_errors = [log for log in post_click_errors if log not in pre_click_errors and log['level'] == 'SEVERE']
                button_related_error = False
                error_message = None
                source_line = None
                for error in new_errors:
                    error_message = error['message'].lower()
                    if text.lower() in error_message or (onclick and onclick.lower() in error_message):
                        button_related_error = True
                        line_match = re.search(r'(\d+):(\d+)', error['message'])
                        if line_match:
                            line_number = int(line_match.group(1))
                            source_line = self.extract_source_line(source, line_number)
                        break

                # Determine button functionality
                is_functional = click_successful and not button_related_error
                is_functional = is_functional and (
                    content_changed or
                    changes_detected or
                    toggle_changed or
                    framework_changes or
                    len(new_requests) > 0 or
                    (onclick and not button_related_error)  # Assume functional if onclick exists and no errors
                )

                if button_related_error:
                    print(f"    [Button {idx:2d}] ❌ FAILED - JavaScript error during click")
                    print(f"                Text: '{text}'")
                    print(f"                Tag: {tag_name}")
                    print(f"                Error: {error_message}")
                    print(f"                Code: {outer_html}")
                    self.broken_buttons.append({
                        'button_text': text,
                        'found_on_page': current_url,
                        'error': f"JavaScript error: {error_message}",
                        'onclick': onclick,
                        'signature': button_signature,
                        'line_info': f"Found on page: {current_url} at button index {idx}",
                        'source_line': source_line,
                        'outer_html': outer_html,
                        'tag_name': tag_name
                    })
                    button_status['error'] = f"JavaScript error: {error_message}"
                    for error in new_errors:
                        error_info = {
                            'message': error['message'],
                            'timestamp': error['timestamp'],
                            'page': current_url,
                            'level': error['level'],
                            'source_line': source_line
                        }
                        if error_info not in self.js_errors:
                            self.js_errors.append(error_info)
                elif not is_functional:
                    print(f"    [Button {idx:2d}] ❌ FAILED - No detectable effect or navigation")
                    print(f"                Text: '{text}'")
                    print(f"                Tag: {tag_name}")
                    print(f"                Code: {outer_html}")
                    self.broken_buttons.append({
                        'button_text': text,
                        'found_on_page': current_url,
                        'error': "No detectable effect or navigation",
                        'onclick': onclick,
                        'signature': button_signature,
                        'line_info': f"Found on page: {current_url} at button index {idx}",
                        'outer_html': outer_html,
                        'tag_name': tag_name
                    })
                    button_status['error'] = "No detectable effect or navigation"
                else:
                    button_status['functional'] = True
                    if new_url := driver.current_url != current_page_url:
                        print(f"    [Button {idx:2d}] {tag_icon} {visibility_icon} {enabled_icon} 🔄 NAVIGATED to: {new_url}")
                        driver.back()
                        time.sleep(WAIT_TIME)
                        self.wait_for_js_load(driver, wait)
                        button_status['action'] = f"Navigated to {new_url}"
                    elif is_toggle:
                        print(f"    [Button {idx:2d}] {tag_icon} {visibility_icon} {enabled_icon} 🔽 TOGGLED")
                        if toggle_changed:
                            print(f"                ARIA-Expanded: {pre_click_aria_expanded} → {post_click_aria_expanded}")
                            if associated_content_selector:
                                print(f"                Associated Content: {associated_content_selector} {'visible' if post_click_associated_content_visible else 'hidden'}")
                        if content_changed or changes_detected:
                            print(f"                Content changed after toggle")
                        if framework_changes:
                            print(f"                Framework-specific changes detected (e.g., Lit)")
                        self.check_for_js_errors(driver)
                        try:
                            driver.execute_script("arguments[0].scrollIntoView({behavior: 'smooth', block: 'center'});", button_element)
                            time.sleep(0.5)
                            ActionChains(driver).move_to_element(button_element).click().perform()
                        except:
                            driver.execute_script("arguments[0].click();", button_element)
                        time.sleep(AJAX_WAIT_TIME)
                        self.wait_for_ajax_completion(driver, wait)
                        self.capture_network_requests(driver, f"Post-toggle-back for button {idx}")
                        post_toggle_hash = self.get_page_content_hash(driver)
                        toggle_back_changed = post_click_hash != post_toggle_hash if post_click_hash and post_toggle_hash else False
                        print(f"                🔼 TOGGLED back")
                        if toggle_back_changed or changes_detected:
                            print(f"                Content changed after toggle back")
                        self.check_for_js_errors(driver)
                        button_status['action'] = "Toggled"
                        button_status['toggle_success'] = toggle_changed
                    else:
                        print(f"    [Button {idx:2d}] {tag_icon} {visibility_icon} {enabled_icon} ✅ CLICKED")
                        if content_changed or changes_detected:
                            print(f"                Content changed after click")
                        if framework_changes:
                            print(f"                Framework-specific changes detected (e.g., Lit)")
                        if new_requests:
                            print(f"                Triggered {len(new_requests)} network requests")
                        if onclick and not button_related_error:
                            print(f"                OnClick executed: '{onclick[:60]}{'...' if len(onclick) > 60 else ''}'")
                        button_status['action'] = "Clicked, no navigation"
                        button_status['content_changed'] = content_changed or changes_detected
                        button_status['network_requests_triggered'] = len(new_requests) > 0
                    print(f"                Text: '{text}'")
                    print(f"                Tag: {tag_name}")
                    print(f"                Code: {outer_html}")

                self.button_statuses.append(button_status)

            except Exception as e:
                print(f"    [Button {idx:2d}] ❌ ERROR - {e.__class__.__name__}: {str(e)}")
                print(f"                Text: '{text}'")
                print(f"                Tag: {tag_name}")
                print(f"                Code: {outer_html}")
                self.broken_buttons.append({
                    'button_text': text,
                    'found_on_page': current_url,
                    'error': f"{e.__class__.__name__}: {str(e)}",
                    'onclick': onclick,
                    'signature': button_signature,
                    'line_info': f"Found on page: {current_url} at button index {idx}",
                    'outer_html': outer_html,
                    'tag_name': tag_name
                })
                button_status['error'] = f"{e.__class__.__name__}: {str(e)}"
                self.button_statuses.append(button_status)

        self.log_with_timestamp(f"Button testing complete: {buttons_tested} tested, {buttons_skipped} skipped (duplicates)")
        
    def crawl_page(self, url, depth, driver, wait, base_domain):
        """Enhanced crawling with network tab tracking"""
        # Check stop flag BEFORE processing this page
        if self.session:
            # Reload session to get latest stop flag from persistent storage
            try:
                updated_session = load_session(self.session.session_id)
                if updated_session and updated_session.should_stop:
                    self.log_with_timestamp("Stop flag detected - terminating crawl", "INFO")
                    self.session.should_stop = True
                    return
            except Exception as e:
                self.log_with_timestamp(f"Failed to check stop flag: {str(e)}", "WARNING")

        if url in self.visited:
            self.log_with_timestamp(f"Skipping page {url}: Already visited", "INFO")
            return
        self.visited.add(url)

        # Update session progress
        if self.session:
            self.session.current_page = url
            # Estimate progress (not perfect but gives feedback)
            self.session.progress = min(90, len(self.visited) * 10)
            # Save session state periodically (every 5 pages to avoid too many saves)
            if len(self.visited) % 5 == 0:
                try:
                    save_session(self.session)
                except Exception as e:
                    self.log_with_timestamp(f"Failed to save session: {str(e)}", "WARNING")

        print(f"\n{'='*90}")
        print(f"🚀 CRAWLING JS-HEAVY SITE: {url}")
        print(f"📊 DEPTH: {depth} | PAGES VISITED: {len(self.visited)} | JS ERRORS: {len(self.js_errors)}")
        print(f"{'='*90}")
        self.log_with_timestamp(f"Loading JS-heavy page: {url}")
        try:
            driver.get(url)
            self.wait_for_js_load(driver, wait)
            self.check_for_js_errors(driver)
            self.capture_network_requests(driver, f"Initial load of {url}")
            page_title = driver.title or "No Title"
            self.log_with_timestamp(f"JS page loaded: '{page_title}'")
        except WebDriverException as e:
            self.log_with_timestamp(f"Failed to load JS page: {str(e)}", "ERROR")
            return
        self.advanced_scroll_with_js_detection(driver, wait)
        links_data, buttons_data, images_data = self.collect_all_elements_with_js(driver, wait)
        print(f"\n🔗 TESTING LINKS ({len(links_data)} found with JS detection):")
        print("-" * 70)
        working_internal_links = self.test_collected_links(links_data, url, base_domain)
        print(f"\n🔘 TESTING BUTTONS ({len(buttons_data)} found with JS detection):")
        print("-" * 70)
        self.test_collected_buttons_js(driver, buttons_data, url, wait)
        print(f"\n🖼️ TESTING IMAGES ({len(images_data)} found with JS detection):")
        print("-" * 70)
        self.test_collected_images(images_data, url)
        self.check_for_js_errors(driver)
        new_links = [link for link in working_internal_links if link not in self.visited]
        if new_links:
            print(f"\n📋 FOUND {len(new_links)} NEW LINKS FOR JS CRAWLING")
        for link_url in working_internal_links:
            if link_url not in self.visited:
                self.crawl_page(link_url, depth + 1, driver, wait, base_domain)

    def generate_report(self, base_url):
        """Generate comprehensive crawl report focusing only on errors, broken links, broken images, and broken buttons"""
        report = []
        report.append("=" * 80 + "\n")
        report.append(f"WEBSITE CRAWL REPORT - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        report.append("=" * 80 + "\n")
        
        total_internal = len([link for link in self.internal_links if link['type'] in ['internal', 'subdomain', 'query-based']])
        total_external = len([link for link in self.external_links if link['type'] == 'external'])
        total_images = len(self.checked_images)
        
        report.append("-" * 80 + "\n")
        report.append(f"{'Base URL':<20} : {base_url}\n")
        report.append(f"{'Pages Visited':<20} : {len(self.visited)}\n")
        report.append(f"{'Links Tested':<20} : {len(self.checked_links)}\n")
        report.append(f"{'Buttons Tested':<20} : {len(self.checked_buttons)}\n")
        report.append(f"{'Images Tested':<20} : {len(self.checked_images)}\n")
        report.append(f"{'JavaScript Errors':<20} : {len(self.js_errors)}\n")
        report.append(f"{'Internal Links':<20} : {total_internal}\n")
        report.append(f"{'External Links':<20} : {total_external}\n")
        report.append(f"{'Broken Links':<20} : {len(self.broken_links)}\n")
        report.append(f"{'Broken Buttons':<20} : {len(self.broken_buttons)}\n")
        report.append(f"{'Broken Images':<20} : {len(self.broken_images)}\n")
        report.append("\n")
        
        issues_found = False
        
        if self.js_errors:
            issues_found = True
            report.append("🐛 JavaScript Errors Detected\n")
            report.append("-" * 80 + "\n")
            for i, error in enumerate(self.js_errors, 1):
                report.append(f"Error {i:02d}:\n")
                report.append(f"  {'Error Message':<18} : {error['message']}\n")
                report.append(f"  {'Page':<18} : {error['page']}\n")
                if error.get('source_line'):
                    report.append(f"  {'Source Line':<18} : {error['source_line']}\n")
                report.append("-" * 80 + "\n")
        
        if self.broken_links:
            issues_found = True
            report.append("❌ Broken Links\n")
            report.append("-" * 80 + "\n")
            for i, link in enumerate(self.broken_links, 1):
                report.append(f"Link {i:02d}:\n")
                report.append(f"  {'Type':<18} : {link['type']}\n")
                report.append(f"  {'URL':<18} : {link['url']}\n")
                report.append(f"  {'Status':<18} : {link['status_code']}\n")
                report.append(f"  {'Visible':<18} : {link.get('visible', 'Unknown')}\n")
                report.append(f"  {'Found On':<18} : {link['found_on_page']}\n")
                report.append(f"  {'Tag':<18} : {link.get('tag_name', 'Unknown')}\n")
                if link.get('is_query_based'):
                    report.append(f"  {'Query-based':<18} : Yes\n")
                report.append(f"  {'Code':<18} : {link.get('outer_html', 'Unknown')}\n")
                report.append("-" * 80 + "\n")
        
        if self.broken_buttons:
            issues_found = True
            report.append("❌ Broken Buttons\n")
            report.append("-" * 80 + "\n")
            for i, button in enumerate(self.broken_buttons, 1):
                report.append(f"Button {i:02d}:\n")
                report.append(f"  {'Text':<18} : {button['button_text']}\n")
                report.append(f"  {'Error':<18} : {button['error']}\n")
                report.append(f"  {'Found On':<18} : {button['found_on_page']}\n")
                report.append(f"  {'Tag':<18} : {button.get('tag_name', 'Unknown')}\n")
                if button.get('onclick'):
                    report.append(f"  {'OnClick':<18} : {button['onclick']}\n")
                if button.get('source_line'):
                    report.append(f"  {'Source Line':<18} : {button['source_line']}\n")
                report.append(f"  {'Code':<18} : {button.get('outer_html', 'Unknown')}\n")
                report.append("-" * 80 + "\n")
        
        if self.broken_images:
            issues_found = True
            report.append("❌ Broken Images\n")
            report.append("-" * 80 + "\n")
            for i, img in enumerate(self.broken_images, 1):
                report.append(f"Image {i:02d}:\n")
                report.append(f"  {'SRC':<18} : {img['src']}\n")
                report.append(f"  {'Status':<18} : {img['status_code']}\n")
                report.append(f"  {'Visible':<18} : {img.get('visible', 'Unknown')}\n")
                report.append(f"  {'Found On':<18} : {img['found_on_page']}\n")
                report.append(f"  {'Tag':<18} : {img.get('tag_name', 'Unknown')}\n")
                report.append(f"  {'Code':<18} : {img.get('outer_html', 'Unknown')}\n")
                report.append("-" * 80 + "\n")

        if not issues_found:
            report.append("🎉 Success: No Issues Detected\n")
            report.append("-" * 80 + "\n")
            report.append("All links, buttons, and images are working, with no JavaScript errors.\n")
        
        report.append("=" * 80 + "\n")
        return "".join(report)

@app.route('/')
def index():
    """Serve the main HTML dashboard"""
    return render_template('index.html')

@app.route('/start-crawl', methods=['POST'])
def start_crawl():
    """Start a new crawl session in the background"""
    data = request.get_json()
    base_url = data.get('base_url')

    if not base_url:
        return jsonify({'error': 'Base URL is required'}), 400

    # Create new session
    session_id = str(uuid.uuid4())

    with session_lock:
        session = CrawlSession(session_id, base_url)

        # Save session to persistent storage
        save_session(session)

        # Start crawler in background thread
        thread = threading.Thread(target=run_crawler_background, args=(session_id,), daemon=True)
        thread.start()
        session.thread = thread

        # Cache runtime objects
        cache_session_runtime(session)

    return jsonify({
        'session_id': session_id,
        'status': 'started',
        'message': 'Crawl started in background'
    })

@app.route('/session/<session_id>', methods=['GET'])
def get_session(session_id):
    """Get current state of a crawl session"""
    session = load_session(session_id)

    if not session:
        return jsonify({'error': 'Session not found'}), 404

    return jsonify(session.to_dict())

@app.route('/stop-session/<session_id>', methods=['POST'])
def stop_session(session_id):
    """Stop an active crawl session"""
    session = load_session(session_id)

    if not session:
        return jsonify({'error': 'Session not found'}), 404

    if session.status not in ['running', 'initializing']:
        return jsonify({'error': 'Session is not running'}), 400

    try:
        # Set the stop flag in persistent storage
        session.should_stop = True
        session.add_log("Stop requested by user...")
        save_session(session)  # CRITICAL: Save immediately so background thread sees it

        # Try to access driver from cache (may not exist in Modal's stateless environment)
        cached = crawl_sessions_cache.get(session_id, {})
        driver = cached.get('driver')

        if driver:
            try:
                driver.quit()
                session.add_log("WebDriver closed")
            except Exception as e:
                session.add_log(f"Error closing WebDriver: {str(e)}")
        else:
            session.add_log("WebDriver not found in cache - relying on should_stop flag")

        # Update session status
        session.status = "stopped"
        session.completed_at = datetime.now()
        session.add_log("Session stop signal sent. Background process will terminate.")
        save_session(session)

        # Clean up cache
        if session_id in crawl_sessions_cache:
            del crawl_sessions_cache[session_id]

        return jsonify({
            'success': True,
            'message': 'Session stop signal sent',
            'session': session.to_dict()
        })

    except Exception as e:
        session.add_log(f"Error stopping session: {str(e)}")
        save_session(session)
        return jsonify({'error': f'Failed to stop session: {str(e)}'}), 500

@app.route('/stream-progress/<session_id>')
def stream_progress(session_id):
    """Server-Sent Events endpoint to stream crawl progress"""

    def generate():
        """Generate SSE stream"""
        session = load_session(session_id)

        if not session:
            yield f"data: {json.dumps({'error': 'Session not found'})}\n\n"
            return

        # Send initial state
        yield f"data: {json.dumps(session.to_dict())}\n\n"

        # Keep streaming updates while crawl is running
        last_log_count = 0
        while session.status in ['initializing', 'running']:
            time.sleep(1)  # Update every second

            # Reload session from persistent storage to get latest state
            session = load_session(session_id)
            if not session:
                break

            # Check if there are new logs
            if len(session.logs) > last_log_count or session.status != 'running':
                last_log_count = len(session.logs)
                yield f"data: {json.dumps(session.to_dict())}\n\n"

        # Reload final state and send
        session = load_session(session_id)
        if session:
            yield f"data: {json.dumps(session.to_dict())}\n\n"

        # Send completion message
        yield f"data: {json.dumps({'complete': True})}\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection': 'keep-alive'
        }
    )

@app.route('/run-crawler', methods=['POST'])
def run_crawler():
    """Run the crawler with the provided base URL"""
    base_url = request.form.get('base_url')
    if not base_url:
        return jsonify({'error': 'Base URL is required'}), 400
    crawler = Crawler()
    base_domain = urlparse(base_url).netloc
    start_time = datetime.now()
    driver = None
    try:
        with open(CONSOLE_LOG_FILE, 'w', encoding='utf-8') as f:
            f.write(f"CRAWL STARTED: {start_time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write("=" * 90 + "\n")
        driver = crawler.setup_driver()
        wait = WebDriverWait(driver, WAIT_TIME)
        crawler.log_with_timestamp(f"JS-Enhanced crawl starting: {base_url}")
        crawler.crawl_page(base_url, 0, driver, wait, base_domain)
        end_time = datetime.now()
        duration = end_time - start_time
        report = crawler.generate_report(base_url)
        with open(CONSOLE_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write("\n".join(crawler.console_output) + "\n")
        return jsonify({'report': report})
    except TimeoutException:
        crawler.log_with_timestamp("Crawler timed out", "ERROR")
        return jsonify({'error': 'Crawler timed out'}), 500
    except Exception as e:
        crawler.log_with_timestamp(f"Crawler error: {str(e)}", "ERROR")
        return jsonify({'error': str(e)}), 500
    finally:
        if driver:
            driver.quit()
        crawler.log_with_timestamp("🏁 JS-Enhanced crawling completed!")
        with open(CONSOLE_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write("\n".join(crawler.console_output) + "\n")

@app.route('/run-crawler-stream', methods=['POST'])
def run_crawler_stream():
    """Streaming endpoint with structured issues"""
    data = request.get_json()
    base_url = data.get('base_url')
    card_id = data.get('card_id')
    
    if not base_url:
        return jsonify({'error': 'Base URL is required'}), 400
    
    crawler = Crawler()
    driver = None
    try:
        with open(CONSOLE_LOG_FILE, 'w', encoding='utf-8') as f:
            f.write(f"CRAWL STARTED: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write("=" * 90 + "\n")
        driver = crawler.setup_driver()
        wait = WebDriverWait(driver, WAIT_TIME)
        
        try:
            parsed_url = urlparse(base_url)
            base_domain = parsed_url.netloc
            
            crawler.crawl_page(base_url, 0, driver, wait, base_domain)
            
            report = crawler.generate_report(base_url)
            
            screenshot_data = None
            try:
                driver.get(base_url)
                time.sleep(3)
                screenshot = driver.get_screenshot_as_base64()
                screenshot_data = f"data:image/png;base64,{screenshot}"
            except Exception as e:
                crawler.log_with_timestamp(f"Screenshot failed: {str(e)}", "WARNING")
            
            issues = []
            
            for link in crawler.broken_links:
                issues.append({
                    'type': 'Broken Link',
                    'description': f"Status: {link['status_code']} - {link.get('text', 'No text')}",
                    'url': link['url'],
                    'details': f"Found on: {link['found_on_page']}",
                    'tag': link.get('tag_name', 'Unknown'),
                    'query_based': link.get('is_query_based', False)
                })
            
            for button in crawler.broken_buttons:
                issues.append({
                    'type': 'Broken Button',
                    'description': f"{button['error']} - '{button['button_text']}'",
                    'url': None,
                    'details': f"Found on: {button['found_on_page']}",
                    'tag': button.get('tag_name', 'Unknown')
                })
            
            for img in crawler.broken_images:
                issues.append({
                    'type': 'Broken Image',
                    'description': f"Status: {img['status_code']}",
                    'url': img['src'],
                    'details': f"Found on: {img['found_on_page']}",
                    'tag': img.get('tag_name', 'Unknown')
                })
            
            for error in crawler.js_errors:
                issues.append({
                    'type': 'JavaScript Error',
                    'description': error['message'][:100] + ('...' if len(error['message']) > 100 else ''),
                    'url': None,
                    'details': f"Page: {error['page']}"
                })
            
            with open(CONSOLE_LOG_FILE, 'a', encoding='utf-8') as f:
                f.write("\n".join(crawler.console_output) + "\n")
                
            return jsonify({
                'success': True,
                'report': report,
                'screenshot': screenshot_data,
                'issues': issues,
                'summary': {
                    'total_issues': len(issues),
                    'broken_links': len(crawler.broken_links),
                    'broken_buttons': len(crawler.broken_buttons),
                    'broken_images': len(crawler.broken_images),
                    'js_errors': len(crawler.js_errors),
                    'download_links': len(crawler.download_links),
                    'upload_elements': len(crawler.upload_elements)
                }
            })
            
        finally:
            if driver:
                driver.quit()
            
    except Exception as e:
        crawler.log_with_timestamp(f"Crawler error: {str(e)}", "ERROR")
        with open(CONSOLE_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write("\n".join(crawler.console_output) + "\n")
        return jsonify({'error': str(e)}), 500

@app.route('/take-screenshot', methods=['POST'])
def take_screenshot():
    """Take a screenshot of a URL"""
    data = request.get_json()
    url = data.get('url')

    if not url:
        return jsonify({'error': 'URL is required'}), 400

    crawler = Crawler()
    driver = None
    try:
        driver = crawler.setup_driver()
        driver.get(url)
        time.sleep(5)  # Increased wait for Lit rendering
        screenshot = driver.get_screenshot_as_base64()
        return jsonify({
            'screenshot': f'data:image/png;base64,{screenshot}',
            'url': url
        })

    except Exception as e:
        crawler.log_with_timestamp(f"Screenshot error: {str(e)}", "ERROR")
        return jsonify({'error': str(e)}), 500

    finally:
        if driver:
            driver.quit()

@app.route('/check-footer-link', methods=['POST'])
def check_footer_link():
    """Check if a footer link is accessible via HTTP request"""
    data = request.get_json()
    url = data.get('url')

    if not url:
        return jsonify({'error': 'URL is required'}), 400

    try:
        # Use a more realistic browser user agent and headers
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.5',
            'Accept-Encoding': 'gzip, deflate, br',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
        }

        # For some sites, HEAD requests are blocked or return errors, so try GET first
        session = requests.Session()
        
        # First try GET request directly (many sites don't like HEAD requests)
        response = session.get(url, allow_redirects=True, timeout=REQUEST_TIMEOUT, headers=headers)
        
        is_accessible = response.status_code < 400
        status_code = response.status_code

        # Get content type
        content_type = response.headers.get('content-type', '').lower()
        content_disposition = response.headers.get('content-disposition', '').lower()

        # Check if it's a download
        is_download = 'attachment' in content_disposition or content_type in [
            'application/pdf', 'application/octet-stream', 'application/zip',
            'application/x-rar-compressed', 'application/msword',
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            'application/vnd.ms-excel', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'application/vnd.ms-powerpoint', 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
        ]

        # Return the exact HTTP status and reason
        error_message = None
        if not is_accessible:
            # Return the exact HTTP status code and reason
            error_message = f"HTTP {status_code}"
            if hasattr(response, 'reason') and response.reason:
                error_message += f" {response.reason}"

        return jsonify({
            'success': True,
            'accessible': is_accessible,
            'status_code': status_code,
            'content_type': content_type,
            'is_download': is_download,
            'error': error_message,
            'url': url
        })

    except requests.exceptions.Timeout:
        return jsonify({
            'success': True,
            'accessible': False,
            'status_code': 'TIMEOUT',
            'error': 'Request timeout',
            'url': url
        })

    except requests.exceptions.ConnectionError as e:
        return jsonify({
            'success': True,
            'accessible': False,
            'status_code': 'CONNECTION_ERROR',
            'error': str(e),
            'url': url
        })

    except requests.exceptions.SSLError as e:
        return jsonify({
            'success': True,
            'accessible': False,
            'status_code': 'SSL_ERROR',
            'error': str(e),
            'url': url
        })

    except requests.exceptions.RequestException as e:
        return jsonify({
            'success': True,
            'accessible': False,
            'status_code': 'REQUEST_ERROR',
            'error': str(e),
            'url': url
        })

    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500
        
@app.route('/debug-link', methods=['POST'])
def debug_link():
    """Debug endpoint to test link accessibility with different methods"""
    data = request.get_json()
    url = data.get('url')
    
    if not url:
        return jsonify({'error': 'URL is required'}), 400
    
    results = {}
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    }
    
    session = requests.Session()
    
    # Test HEAD request
    try:
        head_response = session.head(url, allow_redirects=True, timeout=10, headers=headers)
        results['head'] = {
            'status_code': head_response.status_code,
            'headers': dict(head_response.headers),
            'success': head_response.status_code < 400
        }
    except Exception as e:
        results['head'] = {'error': str(e)}
    
    # Test GET request
    try:
        get_response = session.get(url, allow_redirects=True, timeout=10, headers=headers)
        results['get'] = {
            'status_code': get_response.status_code,
            'headers': dict(get_response.headers),
            'content_type': get_response.headers.get('content-type'),
            'success': get_response.status_code < 400,
            'content_preview': get_response.text[:500] if get_response.text else None
        }
    except Exception as e:
        results['get'] = {'error': str(e)}
    
    return jsonify(results)

@app.route('/get-link-preview', methods=['POST'])
def get_link_preview():
    """Get preview metadata (title, description, image) for a URL"""
    data = request.get_json()
    url = data.get('url')

    if not url:
        return jsonify({'error': 'URL is required'}), 400

    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
        }

        # Check if it's a PDF or other downloadable file
        is_pdf = url.lower().endswith('.pdf')
        is_downloadable = any(url.lower().endswith(ext) for ext in ['.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.zip', '.rar'])

        if is_downloadable:
            # For downloadable files, try HEAD request to get content info
            response = requests.head(url, allow_redirects=True, timeout=REQUEST_TIMEOUT, headers=headers)
            if response.status_code >= 400:
                response = requests.get(url, allow_redirects=True, timeout=REQUEST_TIMEOUT, headers=headers, stream=True)

            content_type = response.headers.get('content-type', '').lower()
            content_length = response.headers.get('content-length', 'Unknown')

            # Format file size
            file_size = 'Unknown'
            if content_length.isdigit():
                size_bytes = int(content_length)
                if size_bytes < 1024:
                    file_size = f"{size_bytes} bytes"
                elif size_bytes < 1024 * 1024:
                    file_size = f"{size_bytes / 1024:.1f} KB"
                else:
                    file_size = f"{size_bytes / (1024 * 1024):.1f} MB"

            # Get filename from URL
            filename = url.split('/')[-1]

            # Determine file type icon
            file_ext = filename.split('.')[-1].upper() if '.' in filename else 'FILE'

            return jsonify({
                'success': True,
                'title': filename,
                'description': f'{file_ext} file • {file_size}',
                'image': None,
                'url': url,
                'is_file': True,
                'file_type': file_ext,
                'file_size': file_size,
                'content_type': content_type,
                'status_code': response.status_code,
                'accessible': response.status_code < 400
            })

        # For regular web pages, fetch and parse HTML
        response = requests.get(url, allow_redirects=True, timeout=REQUEST_TIMEOUT, headers=headers)

        if response.status_code >= 400:
            return jsonify({
                'success': False,
                'error': f'HTTP {response.status_code}',
                'status_code': response.status_code,
                'accessible': False
            })

        # Parse HTML content
        soup = BeautifulSoup(response.text, 'html.parser')

        # Extract metadata
        # Try Open Graph tags first
        title = None
        description = None
        image = None

        # Title priority: og:title > twitter:title > title tag
        og_title = soup.find('meta', property='og:title')
        twitter_title = soup.find('meta', attrs={'name': 'twitter:title'})
        title_tag = soup.find('title')

        if og_title and og_title.get('content'):
            title = og_title['content']
        elif twitter_title and twitter_title.get('content'):
            title = twitter_title['content']
        elif title_tag:
            title = title_tag.get_text().strip()
        else:
            # Fallback to URL domain
            parsed_url = urlparse(url)
            title = parsed_url.netloc

        # Description priority: og:description > twitter:description > meta description
        og_desc = soup.find('meta', property='og:description')
        twitter_desc = soup.find('meta', attrs={'name': 'twitter:description'})
        meta_desc = soup.find('meta', attrs={'name': 'description'})

        if og_desc and og_desc.get('content'):
            description = og_desc['content']
        elif twitter_desc and twitter_desc.get('content'):
            description = twitter_desc['content']
        elif meta_desc and meta_desc.get('content'):
            description = meta_desc['content']
        else:
            description = ''

        # Image priority: og:image > twitter:image > first img src
        og_image = soup.find('meta', property='og:image')
        twitter_image = soup.find('meta', attrs={'name': 'twitter:image'})

        if og_image and og_image.get('content'):
            image = og_image['content']
        elif twitter_image and twitter_image.get('content'):
            image = twitter_image['content']
        else:
            # Try to find first meaningful image
            first_img = soup.find('img', src=True)
            if first_img:
                image = first_img['src']

        # Make image URL absolute if it's relative
        if image and not image.startswith('http'):
            image = urljoin(url, image)

        # Limit description length
        if description and len(description) > 200:
            description = description[:197] + '...'

        return jsonify({
            'success': True,
            'title': title,
            'description': description,
            'image': image,
            'url': url,
            'is_file': False,
            'status_code': response.status_code,
            'accessible': True
        })

    except requests.exceptions.Timeout:
        return jsonify({
            'success': False,
            'error': 'Request timeout',
            'status_code': 'TIMEOUT',
            'accessible': False
        })
    except requests.exceptions.ConnectionError:
        return jsonify({
            'success': False,
            'error': 'Connection error',
            'status_code': 'CONNECTION_ERROR',
            'accessible': False
        })
    except requests.exceptions.SSLError:
        return jsonify({
            'success': False,
            'error': 'SSL error',
            'status_code': 'SSL_ERROR',
            'accessible': False
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e),
            'accessible': False
        }), 500

# --- PERSISTENT LOGS ENDPOINTS ---

@app.route('/logs/list', methods=['GET'])
def list_saved_logs():
    """List all saved log files with metadata"""
    try:
        logs_dir = get_logs_directory()

        if not os.path.exists(logs_dir):
            return jsonify({'logs': [], 'reports': []})

        log_files = []
        report_files = []

        for filename in os.listdir(logs_dir):
            filepath = os.path.join(logs_dir, filename)
            if not os.path.isfile(filepath):
                continue

            # Get file stats
            stat_info = os.stat(filepath)
            file_info = {
                'filename': filename,
                'size': stat_info.st_size,
                'modified': datetime.fromtimestamp(stat_info.st_mtime).isoformat(),
                'created': datetime.fromtimestamp(stat_info.st_ctime).isoformat()
            }

            # Parse filename to extract metadata
            parts = filename.replace('.txt', '').split('_')
            if len(parts) >= 3:
                file_info['timestamp'] = f"{parts[0]}_{parts[1]}"
                file_info['domain'] = '_'.join(parts[2:-1]) if len(parts) > 3 else parts[2]
                file_info['session_id_short'] = parts[-1]

            # Categorize as log or report
            if 'report' in filename.lower() or filename.count('_') >= 4:
                report_files.append(file_info)
            else:
                log_files.append(file_info)

        # Sort by modified time (newest first)
        log_files.sort(key=lambda x: x['modified'], reverse=True)
        report_files.sort(key=lambda x: x['modified'], reverse=True)

        return jsonify({
            'logs': log_files,
            'reports': report_files,
            'total': len(log_files) + len(report_files)
        })

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/logs/download/<filename>', methods=['GET'])
def download_log(filename):
    """Download a specific log or report file"""
    try:
        # Security: prevent path traversal
        if '..' in filename or '/' in filename or '\\' in filename:
            return jsonify({'error': 'Invalid filename'}), 400

        logs_dir = get_logs_directory()
        filepath = os.path.join(logs_dir, filename)

        if not os.path.exists(filepath):
            return jsonify({'error': 'File not found'}), 404

        # Read and return file content
        with open(filepath, 'r', encoding='utf-8') as f:
            content = f.read()

        return Response(
            content,
            mimetype='text/plain',
            headers={
                'Content-Disposition': f'attachment; filename={filename}',
                'Content-Type': 'text/plain; charset=utf-8'
            }
        )

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/logs/view/<filename>', methods=['GET'])
def view_log(filename):
    """View a specific log or report file content as JSON"""
    try:
        # Security: prevent path traversal
        if '..' in filename or '/' in filename or '\\' in filename:
            return jsonify({'error': 'Invalid filename'}), 400

        logs_dir = get_logs_directory()
        filepath = os.path.join(logs_dir, filename)

        if not os.path.exists(filepath):
            return jsonify({'error': 'File not found'}), 404

        # Read file content
        with open(filepath, 'r', encoding='utf-8') as f:
            content = f.read()

        # Get file metadata
        stat_info = os.stat(filepath)

        return jsonify({
            'filename': filename,
            'content': content,
            'size': stat_info.st_size,
            'modified': datetime.fromtimestamp(stat_info.st_mtime).isoformat(),
            'created': datetime.fromtimestamp(stat_info.st_ctime).isoformat()
        })

    except Exception as e:
        return jsonify({'error': str(e)}), 500

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False, threaded=True)