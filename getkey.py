import json, time, urllib.request, urllib.error
base = "https://d2fx6o52qv8n2b.cloudfront.net"
h = {"Content-Type": "application/json", "User-Agent": "x"}

def call(path, data=None, headers=h):
    for attempt in range(8):
        try:
            r = urllib.request.Request(base + path, data=data, headers=headers)
            return json.loads(urllib.request.urlopen(r, timeout=30).read())
        except urllib.error.HTTPError as e:
            print("Server said", e.code, "- retrying in 3 seconds")
            if e.code not in (429, 500, 502, 503, 504):
                raise
        except Exception as e:
            print("Problem:", e, "- retrying")
        time.sleep(3)
    raise SystemExit("Still failing. Try again in a few minutes.")

t = call("/v1/sandbox/tenants", b'{"name":"mine"}')
key = t["api_key"]
print("KEY:", key)
h2 = dict(h, Authorization="Bearer " + key)
for n in call("/v1/ndr?status=open&page=1&per_page=3", None, h2)["data"]:
    print("AWB:", n["awb"], n["reason_code"])