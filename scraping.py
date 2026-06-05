from playwright.sync_api import sync_playwright
import csv
import time
from urllib.parse import urlparse

# Scrape server summaries from one listing page, and return total page count on page 1.
def scrape_page(page, page_num):
    # Build the paginated URL, e.g. https://mcp.so/servers?page=2
    url = f"https://mcp.so/servers?page={page_num}"
    print(f"[INFO] Scraping page {page_num}...")
    
    # Open the page and wait for DOM readiness before querying selectors.
    page.goto(url, timeout=60000)
    page.wait_for_load_state("domcontentloaded")
    
    # Wait until server cards are visible.
    page.wait_for_selector("a[href^='/server/']", timeout=15000)

    # Extract card fields in browser context to reduce Python-side parsing overhead.
    servers = page.evaluate("""
        () => {
            const cards = document.querySelectorAll('a[href^="/server/"]');
            return Array.from(cards).map(card => {
                const h3 = card.querySelector('h3');
                return {
                    name:        h3  ? h3.textContent.trim()  : '',
                    url:         'https://mcp.so' + card.getAttribute('href'),
                };
            });
        }
    """)

    # Read total pages (only once on page 1).
    total_pages = None
    if page_num == 1:
        # Parse the maximum numeric page from the pagination component.
        total_pages = page.evaluate("""
            () => {
                const links = document.querySelectorAll('nav[aria-label="pagination"] a');
                let max = 1;
                links.forEach(a => {
                    const n = parseInt(a.textContent.trim());
                    if (!isNaN(n) && n > max) max = n;
                });
                return max;
            }
        """)
        print(f"[INFO] Total pages: {total_pages}")
    return servers, total_pages

def normalize_repo_url(url):
    if not url:
        return ""

    try:
        parsed = urlparse(url.strip())
    except Exception:
        return ""

    if parsed.netloc.lower() not in {"github.com", "www.github.com"}:
        return ""

    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return ""

    owner = parts[0].strip()
    repo = parts[1].strip()
    if repo.endswith(".git"):
        repo = repo[:-4]

    if not owner or not repo:
        return ""

    return f"https://github.com/{owner}/{repo}"


def parse_server_tokens(server_url):
    # server_url format: https://mcp.so/server/<slug>/<author>
    try:
        parts = [p for p in urlparse(server_url).path.split("/") if p]
        if len(parts) >= 3 and parts[0] == "server":
            return {parts[1].lower(), parts[2].lower()}
    except Exception:
        pass
    return set()


def choose_best_repo_link(candidates, server_url):
    tokens = parse_server_tokens(server_url)
    best_repo = ""
    best_score = float("-inf")

    for c in candidates:
        raw_href = (c.get("href") or "").strip()
        text = (c.get("text") or "").strip().lower()
        repo_url = normalize_repo_url(raw_href)
        if not repo_url:
            continue

        score = 0
        repo_lower = repo_url.lower()

        # Prefer explicit "Visit Server" style repository links.
        if "visit server" in text:
            score += 10
        if "repo" in text:
            score += 4
        if "github" in text:
            score += 2

        # Prefer links matching server slug/author to avoid site-level repositories.
        for t in tokens:
            if t and t in repo_lower:
                score += 5

        # Down-rank issue/PR navigation links.
        lowered_href = raw_href.lower()
        if "/issues" in lowered_href or "/pull" in lowered_href:
            score -= 3

        if score > best_score:
            best_score = score
            best_repo = repo_url

    return best_repo


# Extract the most likely correct GitHub repository from a server detail page.
def scrape_github_repo(page, server_url):
    page.goto(server_url, timeout=60000)
    page.wait_for_load_state("domcontentloaded")

    candidates = page.evaluate("""
        () => {
            const anchors = Array.from(document.querySelectorAll('a[href]'));
            return anchors
                .map(a => ({
                    href: a.href || '',
                    text: (a.textContent || '').trim(),
                }))
                .filter(item => item.href.includes('github.com/'));
        }
    """)

    return choose_best_repo_link(candidates, server_url)

def is_valid_repo_link(repo_url):
    if not repo_url:
        return False
    normalized = repo_url.strip().lower()
    if not normalized:
        return False
    # Filter obviously invalid/404-like links.
    if "404" in normalized:
        return False
    return normalized.startswith("https://github.com/")

# Scrape listing pages, then resolve GitHub repository links from detail pages.
def scrape_all(max_pages=None):
    all_servers = []
    rows = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        list_page = browser.new_page()
        detail_page = browser.new_page()
        # Page 1: fetch total page count.
        servers, total_pages = scrape_page(list_page, 1)
        all_servers.extend(servers)
        # If max_pages is provided, cap by the smaller value.
        if max_pages:
            total_pages = min(total_pages, max_pages)
        # Remaining pages.
        for i in range(2, total_pages + 1):
            try:
                servers, _ = scrape_page(list_page, i)
                all_servers.extend(servers)
                time.sleep(1)  # Polite interval between listing page requests.
            except Exception as e:
                print(f"[ERROR] Failed on page {i}: {e}")

        # De-duplicate by server detail URL to avoid repeated detail fetches.
        seen_server_urls = set()
        unique_servers = []
        for s in all_servers:
            server_url = s.get("url", "").strip()
            if server_url and server_url not in seen_server_urls:
                seen_server_urls.add(server_url)
                unique_servers.append(s)
        print(f"[INFO] Resolving GitHub links, total servers: {len(unique_servers)}")
        for idx, s in enumerate(unique_servers, start=1):
            name = (s.get("name") or "").strip()
            server_url = (s.get("url") or "").strip()
            if not name or not server_url:
                continue
            try:
                repo = scrape_github_repo(detail_page, server_url).strip()
                if is_valid_repo_link(repo):
                    rows.append({"server_name": name, "github_repo": repo})
                print(f"   [{idx}/{len(unique_servers)}] {name}")
                time.sleep(0.5)  # Interval between detail page requests.
            except Exception as e:
                print(f"[WARN] Detail page failed: {server_url} -> {e}")

        browser.close()
    # De-duplicate by repository URL to avoid duplicate output rows.
    seen_repo_urls = set()
    unique_rows = []
    for r in rows:
        repo = r["github_repo"]
        if repo not in seen_repo_urls:
            seen_repo_urls.add(repo)
            unique_rows.append(r)
    return unique_rows

def write_csv(rows, output_path):
    with open(output_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["server name", "github repo"])
        for row in rows:
            writer.writerow([row["server_name"], row["github_repo"]])

def write_clone_script(rows, output_path):
    with open(output_path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(f"git clone {row['github_repo']}\n")

if __name__ == "__main__":
    # records = scrape_all(max_pages=1)
    records = scrape_all()
    csv_path = "mcp_servers_github.csv"
    sh_path = "clone_repos.sh"
    write_csv(records, csv_path)
    write_clone_script(records, sh_path)
    print(f"\n[OK] Exported records: {len(records)}")
    print(f"[FILE] CSV: {csv_path}")
    print(f"[FILE] SH : {sh_path}")