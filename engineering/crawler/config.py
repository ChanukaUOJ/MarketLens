import os

BACKEND_BASE_URL = os.getenv("BACKEND_URL", "http://backend:8080/api/v1/crawler")
BATCH_SIZE = 10

# Browser tabs open at once while crawling detail pages. Each Chromium tab can
# take a few hundred MB, so keep this low on memory-limited hosts like Choreo.
CRAWL_CONCURRENCY = int(os.getenv("CRAWL_CONCURRENCY", "2"))

# Chromium never gives back all the memory a page used, so over thousands of
# pages a long crawl keeps growing until the container is OOM-killed. The
# browser crawlers start a fresh browser session after this many pages (ikman,
# governmentjobs) or jobs (topjobs), which frees what the old one held.
BROWSER_RECYCLE_AFTER = int(os.getenv("BROWSER_RECYCLE_AFTER", "200"))

MAX_JOB_FAILURE_RATIO = float(os.getenv("MAX_JOB_FAILURE_RATIO", "0.2"))
MIN_JOBS_FOR_FAILURE = int(os.getenv("MIN_JOBS_FOR_FAILURE", "20"))

THUNDER_BASE_URL = os.getenv("THUNDER_BASE_URL")
THUNDER_CLIENT_ID = os.getenv("THUNDER_CLIENT_ID")
THUNDER_CLIENT_SECRET = os.getenv("THUNDER_CLIENT_SECRET")
THUNDER_RESOURCE = os.getenv("THUNDER_RESOURCE")
THUNDER_VERIFY_TLS = os.getenv("THUNDER_INSECURE_TLS", "true").lower() != "true"
