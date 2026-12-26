import os, urllib.request, urllib.error
key = os.environ.get("TMS_API_KEY", "")
print("Key length:", len(key))
req = urllib.request.Request(
    "https://d2fx6o52qv8n2b.cloudfront.net/v1/shipments/DLVE694100000",
    headers={"Authorization": "Bearer " + key, "User-Agent": "x"},
)
try:
    print("OK", urllib.request.urlopen(req).status)
except urllib.error.HTTPError as e:
    print("Rejected", e.code, e.read().decode()[:200])