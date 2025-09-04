import requests
import urllib.parse
from datetime import datetime
import time
import concurrent.futures

def format_url(url):
    """Replace spaces with %20 in the URL"""
    return urllib.parse.quote(url, safe=':/?&=,')

def test_url_accessibility(url, timeout=10):
    """Test if a URL is accessible and return the status"""
    formatted_url = format_url(url)
    
    try:
        response = requests.get(formatted_url, timeout=timeout, allow_redirects=True)
        status_code = response.status_code
        if 200 <= status_code < 400:
            return (url, formatted_url, status_code, "Accessible", "")
        else:
            return (url, formatted_url, status_code, "Not Accessible", f"HTTP Error: {status_code}")
    except requests.exceptions.RequestException as e:
        return (url, formatted_url, "N/A", "Not Accessible", str(e))

def generate_report(results, filename=None):
    """Generate a report of the URL testing results"""
    if filename is None:
        filename = f"url_accessibility_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    
    accessible_count = sum(1 for result in results if result[3] == "Accessible")
    total_count = len(results)
    
    with open(filename, 'w') as f:
        f.write("URL ACCESSIBILITY TEST REPORT\n")
        f.write("=" * 50 + "\n")
        f.write(f"Generated on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"Total URLs tested: {total_count}\n")
        f.write(f"Accessible URLs: {accessible_count}\n")
        f.write(f"Inaccessible URLs: {total_count - accessible_count}\n")
        f.write("=" * 50 + "\n\n")
        
        for i, (original_url, formatted_url, status_code, accessibility, error) in enumerate(results, 1):
            f.write(f"URL {i}:\n")
            f.write(f"  Original: {original_url}\n")
            f.write(f"  Formatted: {formatted_url}\n")
            f.write(f"  Status: {accessibility}\n")
            if status_code != "N/A":
                f.write(f"  Status Code: {status_code}\n")
            if error:
                f.write(f"  Error: {error}\n")
            f.write("\n")
    
    return filename

def main():
    print("URL Accessibility Tester")
    print("=" * 50)
    print("Paste your URLs (one per line). Press Enter twice to finish:")
    
    # Read URLs from user input
    urls = []
    while True:
        try:
            line = input()
            if line.strip() == "":
                break
            urls.append(line.strip())
        except EOFError:
            break
    
    if not urls:
        print("No URLs provided. Exiting.")
        return
    
    print(f"\nTesting {len(urls)} URLs...")
    
    # Test URLs with multithreading for faster processing
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        future_to_url = {executor.submit(test_url_accessibility, url): url for url in urls}
        for i, future in enumerate(concurrent.futures.as_completed(future_to_url), 1):
            url = future_to_url[future]
            try:
                result = future.result()
                results.append(result)
                print(f"Tested {i}/{len(urls)}: {url} -> {result[3]}")
            except Exception as e:
                results.append((url, format_url(url), "N/A", "Error", str(e)))
                print(f"Tested {i}/{len(urls)}: {url} -> Error")
    
    # Generate report
    report_filename = generate_report(results)
    print(f"\nReport generated: {report_filename}")
    
    # Display summary
    accessible = sum(1 for result in results if result[3] == "Accessible")
    print(f"\nSummary: {accessible}/{len(urls)} URLs accessible")
    
    # Show inaccessible URLs
    inaccessible = [result[0] for result in results if result[3] != "Accessible"]
    if inaccessible:
        print("\nInaccessible URLs:")
        for url in inaccessible:
            print(f"  - {url}")

if __name__ == "__main__":
    main()