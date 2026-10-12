import os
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

# Shared Drives / shared folders need these flags on every files.* call.
DRIVE_FLAGS = {
    "supportsAllDrives": True,
}
DRIVE_LIST_FLAGS = {
    **DRIVE_FLAGS,
    "includeItemsFromAllDrives": True,
    "corpora": "allDrives",
}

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

def verify_gdrive_folder(service, folder_id):
    """Confirm the configured folder ID is reachable (incl. Shared Drives)."""
    if not folder_id:
        raise SystemExit("Missing required secret: GDRIVE_FOLDER_ID")

    try:
        meta = service.files().get(
            fileId=folder_id,
            fields="id, name, mimeType, driveId, capabilities",
            **DRIVE_FLAGS,
        ).execute()
    except Exception as e:
        raise SystemExit(
            f"Cannot access GDRIVE_FOLDER_ID={folder_id!r}. "
            f"Use the folder ID from the shared folder URL (not your My Drive root). "
            f"OAuth scope should be https://www.googleapis.com/auth/drive. "
            f"API error: {e}"
        )

    if meta.get("mimeType") != "application/vnd.google-apps.folder":
        raise SystemExit(
            f"GDRIVE_FOLDER_ID={folder_id!r} is not a folder (mimeType={meta.get('mimeType')})."
        )

    caps = meta.get("capabilities") or {}
    location = f"Shared Drive ({meta['driveId']})" if meta.get("driveId") else "My Drive / shared-with-me"
    print(f"Google Drive target: '{meta.get('name')}' [{location}]")
    if caps.get("canAddChildren") is False:
        raise SystemExit(
            f"Authenticated account cannot add files to '{meta.get('name')}'. "
            "Ask for Editor (or Content manager) access on that shared folder."
        )
    return meta

def get_or_create_gdrive_folder(service, folder_name, parent_id):
    """Search for an existing folder by name under a parent ID, or create it if missing."""
    query = (
        f"name = '{folder_name}' and mimeType = 'application/vnd.google-apps.folder' "
        f"and '{parent_id}' in parents and trashed = false"
    )
    response = service.files().list(
        q=query,
        spaces="drive",
        fields="files(id, name)",
        **DRIVE_LIST_FLAGS,
    ).execute()
    files = response.get("files", [])

    if files:
        return files[0]["id"]

    folder_metadata = {
        "name": folder_name,
        "mimeType": "application/vnd.google-apps.folder",
        "parents": [parent_id],
    }
    folder = service.files().create(
        body=folder_metadata,
        fields="id",
        **DRIVE_FLAGS,
    ).execute()
    return folder.get("id")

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
    response = service.files().list(
        q=query,
        spaces="drive",
        fields="files(id, name, parents)",
        **DRIVE_LIST_FLAGS,
    ).execute()
    existing_files = response.get("files", [])

    if existing_files:
        archive_target_folder_id = get_subpath_folder_id(service, archive_root_id, path_parts)

        for old_file in existing_files:
            file_id = old_file["id"]
            previous_parents = ",".join(old_file.get("parents", []))
            print(f"   Existing file found for {filename}. Moving older version to _Archive...")

            service.files().update(
                fileId=file_id,
                addParents=archive_target_folder_id,
                removeParents=previous_parents,
                fields="id, parents",
                **DRIVE_FLAGS,
            ).execute()

def upload_to_gdrive(service, filename, content, target_folder_id, archive_root_id, path_parts):
    """Upload new backup file to the target Google Drive folder, handling archiving of older versions."""
    handle_existing_file_archiving(service, target_folder_id, filename, archive_root_id, path_parts)

    file_metadata = {
        "name": filename,
        "parents": [target_folder_id],
    }

    media = MediaIoBaseUpload(io.BytesIO(content), mimetype="application/json")
    service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id",
        **DRIVE_FLAGS,
    ).execute()

    print(f"   Successfully uploaded: {filename}")

def figma_get(url):
    """GET a Figma API URL; raise with response body on HTTP errors."""
    headers = {"X-Figma-Token": FIGMA_TOKEN}
    response = requests.get(url, headers=headers)
    if not response.ok:
        detail = response.text.strip() or response.reason
        raise requests.HTTPError(
            f"{response.status_code} Client Error: {detail} for url: {url}",
            response=response,
        )
    return response.json()

def get_team_folders(team_id):
    # v1 /projects requires deprecated projects:read; new PATs use folders:read + v2
    return figma_get(f"https://api.figma.com/v2/teams/{team_id}/folders").get("folders", [])

def get_folder_subfolders(folder_id):
    return figma_get(f"https://api.figma.com/v2/folders/{folder_id}/folders").get("folders", [])

def get_folder_files(folder_id):
    return figma_get(f"https://api.figma.com/v2/folders/{folder_id}/files").get("files", [])

def download_figma_file(file_key):
    url = f"https://api.figma.com/v1/files/{file_key}"
    headers = {"X-Figma-Token": FIGMA_TOKEN}
    response = requests.get(url, headers=headers)
    if not response.ok:
        detail = response.text.strip() or response.reason
        raise requests.HTTPError(
            f"{response.status_code} Client Error: {detail} for url: {url}",
            response=response,
        )
    return response.content

def backup_folder(service, folder, parent_gdrive_id, archive_root_id, path_parts):
    """Backup files in a Figma folder (and nested subfolders) to Drive."""
    folder_id = folder["id"]
    folder_name = folder["name"].replace("/", "_")
    current_path = path_parts + [folder_name]
    print(f"-> Processing Folder: {'/'.join(current_path)}")

    gdrive_folder_id = get_or_create_gdrive_folder(service, folder_name, parent_gdrive_id)

    try:
        files = get_folder_files(folder_id)
    except Exception as e:
        print(f"   Error fetching files for folder {folder_name}: {e}")
        files = []

    for file in files:
        file_key = file.get("key") or file.get("id")
        original_name = file["name"].replace("/", "_")
        base_filename = f"{original_name}.fig"

        try:
            print(f"   Downloading file: {original_name}...")
            file_content = download_figma_file(file_key)
            print(f"   Backing up to folder {'/'.join(current_path)}...")
            upload_to_gdrive(
                service=service,
                filename=base_filename,
                content=file_content,
                target_folder_id=gdrive_folder_id,
                archive_root_id=archive_root_id,
                path_parts=current_path,
            )
        except Exception as e:
            print(f"   Failed to back up {original_name}: {e}")

    try:
        subfolders = get_folder_subfolders(folder_id)
    except Exception as e:
        print(f"   Error fetching subfolders for {folder_name}: {e}")
        return

    for subfolder in subfolders:
        backup_folder(service, subfolder, gdrive_folder_id, archive_root_id, current_path)

def main():
    if not FIGMA_TOKEN:
        raise SystemExit("Missing required secret: FIGMA_TOKEN")
    if not FIGMA_TEAM_IDS:
        raise SystemExit("Missing required secret: FIGMA_TEAM_IDS")

    service = get_gdrive_service()
    target_meta = verify_gdrive_folder(service, BASE_GDRIVE_FOLDER_ID)

    # If GDRIVE_FOLDER_ID already points at "Figma Backup", use it directly.
    if target_meta.get("name") == "Figma Backup":
        backup_root_id = BASE_GDRIVE_FOLDER_ID
    else:
        backup_root_id = get_or_create_gdrive_folder(service, "Figma Backup", BASE_GDRIVE_FOLDER_ID)
    archive_root_id = get_or_create_gdrive_folder(service, "_Archive", backup_root_id)

    for team_id in FIGMA_TEAM_IDS:
        print(f"Scanning Team ID: {team_id}...")
        try:
            folders = get_team_folders(team_id)
        except Exception as e:
            print(f"Error fetching folders for team {team_id}: {e}")
            continue

        for folder in folders:
            backup_folder(service, folder, backup_root_id, archive_root_id, [])

if __name__ == "__main__":
    main()