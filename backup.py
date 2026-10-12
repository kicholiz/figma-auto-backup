import os
import datetime
import requests
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
import io

# Environment Variables (with .strip() to remove accidental newlines or spaces from GitHub Secrets)
FIGMA_TOKEN = os.environ.get("FIGMA_TOKEN", "").strip()
FIGMA_TEAM_IDS = [team_id.strip() for team_id in os.environ.get("FIGMA_TEAM_IDS", "").split(",") if team_id.strip()]
BASE_GDRIVE_FOLDER_ID = os.environ.get("GDRIVE_FOLDER_ID", "").strip()

CLIENT_ID = os.environ.get("GDRIVE_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("GDRIVE_CLIENT_SECRET", "").strip()
REFRESH_TOKEN = os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()

def get_gdrive_service():
    missing = [
        name for name, value in [
            ("GDRIVE_CLIENT_ID", CLIENT_ID),
            ("GDRIVE_CLIENT_SECRET", CLIENT_SECRET),
            ("GDRIVE_REFRESH_TOKEN", REFRESH_TOKEN),
        ]
        if not value
    ]
    if missing:
        raise SystemExit(
            f"Missing required Google Drive secrets: {', '.join(missing)}. "
            "Set them as GitHub Actions secrets (or local env vars)."
        )

    creds = Credentials(
        None,
        refresh_token=REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
    )
    return build("drive", "v3", credentials=creds)

def get_or_create_gdrive_folder(service, folder_name, parent_id):
    """Search for an existing folder by name under a parent ID, or create it if missing."""
    query = f"name = '{folder_name}' and mimeType = 'application/vnd.google-apps.folder' and '{parent_id}' in parents and trashed = false"
    response = service.files().list(q=query, spaces='drive', fields='files(id, name)').execute()
    files = response.get('files', [])
    
    if files:
        return files[0]['id']
    else:
        folder_metadata = {
            'name': folder_name,
            'mimeType': 'application/vnd.google-apps.folder',
            'parents': [parent_id]
        }
        folder = service.files().create(body=folder_metadata, fields='id').execute()
        return folder.get('id')

def get_subpath_folder_id(service, root_folder_id, path_parts):
    """Traverse or create nested folders matching the given path parts."""
    current_parent_id = root_folder_id
    for part in path_parts:
        if part:
            current_parent_id = get_or_create_gdrive_folder(service, part, current_parent_id)
    return current_parent_id

def handle_existing_file_archiving(service, target_folder_id, filename, archive_root_id, path_parts):
    """Check if a file with the exact name already exists. If so, move it to the matching _Archive folder structure."""
    query = f"name = '{filename}' and '{target_folder_id}' in parents and trashed = false"
    response = service.files().list(q=query, spaces='drive', fields='files(id, name, parents)').execute()
    existing_files = response.get('files', [])
    
    if existing_files:
        archive_target_folder_id = get_subpath_folder_id(service, archive_root_id, path_parts)
        
        for old_file in existing_files:
            file_id = old_file['id']
            previous_parents = ",".join(old_file.get('parents', []))
            print(f"   Existing file found for {filename}. Moving older version to _Archive...")
            
            service.files().update(
                fileId=file_id,
                addParents=archive_target_folder_id,
                removeParents=previous_parents,
                fields='id, parents'
            ).execute()

def upload_to_gdrive(service, filename, content, target_folder_id, archive_root_id, path_parts):
    """Upload new backup file to the target Google Drive folder, handling archiving of older versions."""
    handle_existing_file_archiving(service, target_folder_id, filename, archive_root_id, path_parts)
    
    file_metadata = {
        "name": filename,
        "parents": [target_folder_id]
    }
    
    media = MediaIoBaseUpload(io.BytesIO(content), mimetype="application/json")
    uploaded_file = service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id"
    ).execute()
    
    print(f"   Successfully uploaded: {filename}")

def get_team_projects(team_id):
    url = f"https://api.figma.com/v1/teams/{team_id}/projects"
    headers = {"X-Figma-Token": FIGMA_TOKEN}
    response = requests.get(url, headers=headers)
    response.raise_for_status()
    return response.json().get("projects", [])

def get_project_files(project_id):
    url = f"https://api.figma.com/v1/projects/{project_id}/files"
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

def main():
    service = get_gdrive_service()
    timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
    
    backup_root_id = get_or_create_gdrive_folder(service, "Figma Backup", BASE_GDRIVE_FOLDER_ID)
    archive_root_id = get_or_create_gdrive_folder(service, "_Archive", backup_root_id)
    
    for team_id in FIGMA_TEAM_IDS:
        print(f"Scanning Team ID: {team_id}...")
        try:
            projects = get_team_projects(team_id)
        except Exception as e:
            print(f"Error fetching projects for team {team_id}: {e}")
            continue
            
        for project in projects:
            project_id = project["id"]
            project_name = project["name"].replace("/", "_")
            print(f"-> Processing Project: {project_name}")
            
            project_folder_id = get_or_create_gdrive_folder(service, project_name, backup_root_id)
            
            try:
                files = get_project_files(project_id)
            except Exception as e:
                print(f"   Error fetching files for project {project_name}: {e}")
                continue
                
            for file in files:
                file_key = file["key"]
                original_name = file["name"].replace("/", "_")
                
                base_filename = f"{original_name}.fig"
                backup_filename = f"{original_name}_backup_{timestamp}.fig"
                
                try:
                    print(f"   Downloading file: {original_name}...")
                    file_content = download_figma_file(file_key)
                    
                    print(f"   Backing up to folder '{project_name}'...")
                    upload_to_gdrive(
                        service=service,
                        filename=base_filename,
                        content=file_content,
                        target_folder_id=project_folder_id,
                        archive_root_id=archive_root_id,
                        path_parts=[project_name]
                    )
                except Exception as e:
                    print(f"   Failed to back up {original_name}: {e}")

if __name__ == "__main__":
    main()