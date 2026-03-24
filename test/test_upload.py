import requests

with open("dummy.png", "wb") as f:
    f.write(b"dummy")

try:
    res = requests.post("http://127.0.0.1:8000/prescription", files={"file": open("dummy.png", "rb")})
    print(res.status_code, res.text)
except Exception as e:
    print("Error:", e)
