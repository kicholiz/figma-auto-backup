import os
import datetime
import requests
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
import io

# Environment Variables
FIGMA_TOKEN = os.environ["FIGMA_TOKEN"]
FIGMA_PROJECT_ID = os.environ["FIGMA_PROJECT_ID"]
GDRIVE_FOLDER_ID = os.environ["GDRIVE_FOLDER_ID"]

CLIENT_ID = os.environ["GDRIVE_CLIENT_ID"]
CLIENT_SECRET = os.environ["GDRIVE_CLIENT_SECRET"]
REFRESH_TOKEN = os.environ["GDRIVE_REFRESH_TOKEN"]

def get_figma_files():
    url = f"https://api.figma.com/v1/projects/{FIGMA_PROJECT_ID}/files"
    headers = {"X-Figma-Token": FIGMA_TOKEN}
    response = requests.get(url, headers=headers)
    response.raise_for_status()
    return response.json().get("files", [])

def download_figma_file(file_key):
    url = f"https://api.figma.com/v1/files/{file_key}"
    headers = {"X-Figma-Token": FIGMA_TOKEN}
    response = requests.get(url, headers=headers)
    response.raise_for_status()
    return response.content

def upload_to_gdrive(filename, content):
    """Authenticate via OAuth Refresh Token and upload to Google Drive."""
    creds = Credentials(
        None,  # access_token is initially None, will be auto-refreshed
        refresh_token=REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
    )
    
    service = build("drive", "v3", credentials=creds)
    
    file_metadata = {
        "name": filename,
        "parents": [GDRIVE_FOLDER_ID]
    }
    
    media = MediaIoBaseUpload(io.BytesIO(content), mimetype="application/json")
    
    uploaded_file = service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id"
    ).execute()
    
    print(f"Uploaded {filename} (ID: {uploaded_file.get('id')})")

def main():
    timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
    files = get_figma_files()
    
    for file in files:
        file_key = file["key"]
        original_name = file["name"].replace("/", "_")
        backup_filename = f"{original_name}_backup_{timestamp}.fig"
        
        print(f"Downloading {original_name}...")
        file_content = download_figma_file(file_key)
        
        print(f"Uploading {backup_filename} to Google Drive...")
        upload_to_gdrive(backup_filename, file_content)

if __name__ == "__main__":
    main()