"""
Modal Labs deployment wrapper for Website Testing Configuration Dashboard.
Simplified version for Windows users.
"""

import modal
import os

# Create a Modal app for the application
app = modal.App(name="website-testing-dashboard")

# Install Chrome and all necessary dependencies for Selenium web scraping
image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install(
        # Basic utilities
        "wget",
        "unzip",
        "curl",
        "ca-certificates",
        # Chrome dependencies
        "fonts-liberation",
        "libasound2",
        "libatk-bridge2.0-0",
        "libatk1.0-0",
        "libcairo2",
        "libcups2",
        "libdbus-1-3",
        "libdrm2",
        "libexpat1",
        "libgbm1",
        "libglib2.0-0",
        "libnspr4",
        "libnss3",
        "libpango-1.0-0",
        "libx11-6",
        "libxcb1",
        "libxcomposite1",
        "libxdamage1",
        "libxext6",
        "libxfixes3",
        "libxrandr2",
        "libxss1",
        "libxtst6",
        "xdg-utils"
    )
    # Install Google Chrome and ChromeDriver
    .run_commands(
        # Download and install Chrome
        "wget -q https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb",
        "apt-get install -y ./google-chrome-stable_current_amd64.deb || true",
        "apt-get install -f -y",
        "rm google-chrome-stable_current_amd64.deb",
        "google-chrome --version",
    )
    .run_commands(
        # Download and install ChromeDriver matching Chrome version 142
        "wget -q https://storage.googleapis.com/chrome-for-testing-public/142.0.7444.175/linux64/chromedriver-linux64.zip",
        "unzip -q chromedriver-linux64.zip",
        "mv chromedriver-linux64/chromedriver /usr/local/bin/chromedriver",
        "chmod +x /usr/local/bin/chromedriver",
        "rm -rf chromedriver-linux64.zip chromedriver-linux64",
        "chromedriver --version"
    )
    .pip_install(
        "flask==3.0.0",
        "flask-cors==4.0.0",
        "selenium==4.15.0",
        "requests==2.31.0",
        "beautifulsoup4==4.12.2",
    )
    .add_local_dir(
        ".",
        "/root/app",
        ignore=["__pycache__", "*.pyc", "myenv", "venv", ".git", ".modal", "modal_app.py", "*.log"]
    )
)

# Create persistent volume for logs and data
volume = modal.Volume.from_name("website-testing-data", create_if_missing=True)

# Create persistent Dict for session storage
sessions_dict = modal.Dict.from_name("crawl-sessions", create_if_missing=True)

@app.function(
    image=image,
    gpu=None,
    cpu=2.0,
    memory=4096,
    timeout=3600,
    volumes={"/data": volume},
    allow_concurrent_inputs=100,
)
@modal.wsgi_app()
def flask_app():
    """
    Main Flask application served via WSGI.
    """
    import sys
    sys.path.insert(0, "/root/app")

    # Import the Flask app from app.py
    from app import app as flask_application

    # Attach Modal Dict to Flask app config for session storage
    flask_application.config['MODAL_SESSIONS_DICT'] = sessions_dict

    # Return WSGI app
    return flask_application


@app.function(
    image=image,
    cpu=1.0,
    memory=2048,
    timeout=300,
)
def test_selenium_setup():
    """
    Test Selenium setup with pre-installed Chrome and ChromeDriver.
    """
    import sys
    import subprocess
    sys.path.insert(0, "/root/app")

    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service

    try:
        print("Testing Selenium setup...")

        # Verify Chrome is installed
        chrome_version = subprocess.check_output(
            ["google-chrome", "--version"],
            stderr=subprocess.STDOUT
        ).decode().strip()
        print(f"Chrome installed: {chrome_version}")

        # Verify ChromeDriver is installed
        chromedriver_version = subprocess.check_output(
            ["chromedriver", "--version"],
            stderr=subprocess.STDOUT
        ).decode().strip()
        print(f"ChromeDriver installed: {chromedriver_version}")

        # Setup Chrome options
        options = Options()
        options.binary_location = "/usr/bin/google-chrome"  # Explicitly set Chrome binary
        options.add_argument("--headless")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument("--window-size=1920,1080")
        options.add_argument("--disable-blink-features=AutomationControlled")

        # Use pre-installed ChromeDriver
        service = Service("/usr/local/bin/chromedriver")
        driver = webdriver.Chrome(service=service, options=options)

        # Test navigation
        driver.get("https://httpbin.org/html")
        title = driver.title
        print(f"Page title: {title}")

        # Get page source length to verify content loaded
        page_source_length = len(driver.page_source)
        print(f"Page source length: {page_source_length} characters")

        driver.quit()

        print(f"✓ Selenium test successful!")
        return {
            "status": "success",
            "chrome_version": chrome_version,
            "chromedriver_version": chromedriver_version,
            "page_title": title,
            "page_source_length": page_source_length,
            "message": "Selenium setup working correctly"
        }

    except Exception as e:
        import traceback
        error_details = traceback.format_exc()
        print(f"✗ Selenium test failed: {str(e)}")
        print(f"Error details:\n{error_details}")
        return {
            "status": "error",
            "error": str(e),
            "traceback": error_details
        }


@app.function(
    image=image,
    cpu=1.0,
    memory=2048,
    timeout=600,
)
def test_basic_crawler(url: str = "https://httpbin.org/html"):
    """
    Test basic crawler functionality without complex Chrome setup.
    """
    import sys
    sys.path.insert(0, "/root/app")

    try:
        print(f"Testing basic crawler on: {url}")
        
        # Simple requests-based test first
        import requests
        response = requests.get(url, timeout=10)
        
        if response.status_code == 200:
            print(f"✓ Basic HTTP test successful: Status {response.status_code}")
            return {
                "status": "success",
                "http_status": response.status_code,
                "message": "Basic HTTP test passed"
            }
        else:
            return {
                "status": "error",
                "error": f"HTTP {response.status_code}"
            }
            
    except Exception as e:
        print(f"✗ Basic test failed: {str(e)}")
        return {
            "status": "error",
            "error": str(e)
        }


@app.function(
    image=image,
    cpu=1.0,
    memory=2048,
    timeout=300,
)
def check_footer_link(url: str):
    """
    Check a footer link using requests.
    """
    import sys
    sys.path.insert(0, "/root/app")

    from app import app
    import json

    with app.test_client() as client:
        response = client.post('/check-footer-link', 
                             data=json.dumps({'url': url}),
                             content_type='application/json')
        
        result = response.get_json()
        
        print(f"URL: {url}")
        print(f"Accessible: {result.get('accessible', 'Unknown')}")
        print(f"Status Code: {result.get('status_code', 'Unknown')}")
        
        return result


@app.local_entrypoint()
def main():
    """
    Local entrypoint for deployment info.
    """
    print("Website Testing Dashboard - Modal Labs Deployment")
    print("=" * 60)
    print("\nTo deploy:")
    print("  modal deploy modal_website_testing.py")
    print("\nTo test Selenium setup:")
    print("  modal run modal_website_testing.py::test_selenium_setup")
    print("\nTo test basic functionality:")
    print("  modal run modal_website_testing.py::test_basic_crawler")
    print("\n" + "=" * 60)


if __name__ == "__main__":
    main()