import uvicorn
import os

if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    host = os.getenv("HOST", "0.0.0.0")
    print(f"\n=======================================================")
    print(f"  LinkPlease Server Running!")
    print(f"  Open in Browser: http://localhost:{port} or http://127.0.0.1:{port}")
    print(f"=======================================================\n")
    uvicorn.run("app.main:app", host=host, port=port, reload=False)
