import json,time,urllib.request,sys
for _ in range(60):
    try:
        with urllib.request.urlopen('http://127.0.0.1:18765/recovery-build-4',timeout=2) as r:
            data=json.load(r)
        if data == {'build':'MYFX-RECOVERY-4','enabled':True}:
            print('Verified recovery build 4'); sys.exit(0)
    except Exception:
        pass
    time.sleep(1)
print('Correct recovery server not found on port 18765'); sys.exit(1)
