import socket
import httpx
import uvicorn

APP = "main:app"
PORT = 8000


def get_local_ip():
    """Get LAN IP (e.g. 192.168.x.x)"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def get_public_ip():
    """Get public IP (via external service)"""
    try:
        with httpx.Client(timeout=5) as client:
            return client.get("https://api.ipify.org").text
    except Exception:
        return "Unavailable"


if __name__ == "__main__":
    local_ip = get_local_ip()
    public_ip = get_public_ip()

    print("\n🚀 ChromeFetch Server Starting...\n")
    print(f"Local:    http://127.0.0.1:{PORT}")
    print(f"Network:  http://{local_ip}:{PORT}")
    print(f"Public:   http://{public_ip}:{PORT}")
    print("\n(Use public IP only if port forwarding is enabled)\n")

    uvicorn.run(APP, host="0.0.0.0", port=PORT, reload=True)