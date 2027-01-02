#!/usr/bin/python3
import plistlib
import sqlite3
import subprocess
import os
import time
from datetime import datetime
from urllib.parse import unquote, urlparse
from idle_config import (
    APP_SUPPORT_DIR,
    atomic_write_json,
    get_handoff_app,
    get_keep_delay_days,
    load_config,
    parse_keep_entry,
    read_json_file,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = APP_SUPPORT_DIR
WHITELIST_PATH = os.path.join(STATE_DIR, "custom_whitelist.json")
APP_USAGE_PATH = os.path.join(STATE_DIR, "app_usage.json")
APP_AUDIT_CACHE_PATH = os.path.join(STATE_DIR, "app-audit-cache.json")
AUDIT_BUDGET_SECONDS = 5.0
COMMAND_TIMEOUT_SECONDS = 2.0

# Apps we never want to flag
WHITELIST = [
    "Safari.app", "Mail.app", "Messages.app", "Photos.app", 
    "Calendar.app", "Notes.app", "Reminders.app", "Numbers.app", 
    "Pages.app", "Keynote.app", "iMovie.app", "GarageBand.app",
    "App Store.app", "System Settings.app", "iTerm.app"
]
DEFAULT_EXCLUDED_APP_DIRS = ("~/Applications/Local Automation",)
DEFAULT_LAUNCHD_DIRS = (
    "~/Library/LaunchAgents",
    "/Library/LaunchAgents",
    "/Library/LaunchDaemons",
)
DEFAULT_TCC_DB_PATHS = (
    "/Library/Application Support/com.apple.TCC/TCC.db",
    "~/Library/Application Support/com.apple.TCC/TCC.db",
)
PRIVILEGED_TCC_SERVICES = (
    "kTCCServiceSystemPolicyAllFiles",
    "kTCCServiceAccessibility",
    "kTCCServiceListenEvent",
    "kTCCServicePostEvent",
    "kTCCServiceEndpointSecurityClient",
    "kTCCServiceSystemPolicySysAdminFiles",
)
DEFAULT_APP_MIN_AGE_DAYS = 14


def _extract_app_bundle_path(raw_value):
    if not isinstance(raw_value, str) or ".app" not in raw_value:
        return None
    value = raw_value.strip()
    if value.startswith("file://"):
        parsed = urlparse(value)
        value = unquote(parsed.path or "")
    marker = ".app"
    idx = value.find(marker)
    if idx < 0:
        return None
    candidate = value[: idx + len(marker)]
    if candidate.endswith(".app"):
        return os.path.normcase(normalize_app_path(os.path.expanduser(candidate)))
    return None


def launchd_referenced_apps(launchd_dirs=None):
    """Return (app_paths, associated_bundle_ids) referenced by LaunchAgents/LaunchDaemons."""
    raw_dirs = launchd_dirs if launchd_dirs is not None else DEFAULT_LAUNCHD_DIRS
    referenced_paths = set()
    associated_bundle_ids = set()
    for raw_dir in raw_dirs:
        directory = os.path.expanduser(str(raw_dir))
        try:
            entries = os.scandir(directory)
        except OSError:
            continue
        with entries:
            for entry in entries:
                if not entry.name.endswith(".plist"):
                    continue
                try:
                    with open(entry.path, "rb") as handle:
                        plist = plistlib.load(handle)
                except Exception:
                    continue
                if not isinstance(plist, dict):
                    continue
                associated = plist.get("AssociatedBundleIdentifiers")
                if isinstance(associated, str) and associated.strip():
                    associated_bundle_ids.add(associated.strip().lower())
                elif isinstance(associated, list):
                    for item in associated:
                        if isinstance(item, str) and item.strip():
                            associated_bundle_ids.add(item.strip().lower())

                values = []
                if isinstance(plist.get("Program"), str):
                    values.append(plist["Program"])
                if isinstance(plist.get("ProgramArguments"), list):
                    values.extend(arg for arg in plist["ProgramArguments"] if isinstance(arg, str))
                for val in values:
                    bundle = _extract_app_bundle_path(val)
                    if bundle:
                        referenced_paths.add(bundle)
    return referenced_paths, associated_bundle_ids


def launchagent_referenced_app_paths(launch_agents_dirs=None):
    """Return normalized .app bundle paths referenced by active LaunchAgent/LaunchDaemon plists."""
    paths, _bundle_ids = launchd_referenced_apps(launchd_dirs=launch_agents_dirs)
    return paths


def tcc_granted_clients(tcc_db_paths=None, services=PRIVILEGED_TCC_SERVICES):
    """Return (bundle_ids, app_paths) granted privileged TCC permissions (best-effort, read-only)."""
    raw_paths = tcc_db_paths if tcc_db_paths is not None else DEFAULT_TCC_DB_PATHS
    service_list = tuple(services or ())
    if not service_list:
        return set(), set()

    bundle_ids = set()
    app_paths = set()
    placeholders = ",".join("?" for _ in service_list)
    query = (
        f"SELECT DISTINCT client FROM access "
        f"WHERE auth_value = 2 AND service IN ({placeholders})"
    )
    for raw_path in raw_paths:
        db_path = os.path.expanduser(str(raw_path))
        if not os.path.isfile(db_path):
            continue
        conn = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
            for (client,) in conn.execute(query, service_list):
                if not isinstance(client, str) or not client.strip():
                    continue
                cleaned = client.strip()
                if cleaned.startswith("/") or ".app" in cleaned:
                    bundle = _extract_app_bundle_path(cleaned)
                    if bundle:
                        app_paths.add(bundle)
                else:
                    bundle_ids.add(cleaned.lower())
        except (sqlite3.Error, OSError):
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
    return bundle_ids, app_paths


def running_app_paths(timeout=COMMAND_TIMEOUT_SECONDS, command_runner=subprocess.run):
    """Return normalized .app bundle paths for currently running processes."""
    running = set()
    try:
        result = command_runner(
            ["ps", "-Axo", "command"],
            text=True,
            capture_output=True,
            check=False,
            timeout=max(0.1, timeout),
        )
    except (OSError, subprocess.SubprocessError):
        return running
    if result.returncode != 0:
        return running
    for line in (result.stdout or "").splitlines():
        if ".app/" not in line:
            continue
        candidate = line[: line.find(".app/") + 4].strip()
        if candidate.startswith("/"):
            running.add(os.path.normcase(normalize_app_path(candidate)))
    return running


def _load_bundle_info(app_path):
    info_plist = os.path.join(app_path, "Contents", "Info.plist")
    if not os.path.exists(info_plist):
        return {}
    try:
        with open(info_plist, "rb") as handle:
            info = plistlib.load(handle)
    except Exception:
        return {}
    return info if isinstance(info, dict) else {}


def is_background_only_bundle(app_path, info=None):
    bundle_info = _load_bundle_info(app_path) if info is None else info
    return bool(bundle_info.get("LSBackgroundOnly"))


def is_agent_ui_bundle(app_path, info=None):
    bundle_info = _load_bundle_info(app_path) if info is None else info
    return bool(bundle_info.get("LSUIElement"))


def has_system_extensions(app_path):
    return os.path.isdir(os.path.join(app_path, "Contents", "Library", "SystemExtensions"))


def bundle_age_days(app_path, now_ts=None):
    try:
        st = os.stat(app_path)
    except OSError:
        return None
    created_or_mod = getattr(st, "st_birthtime", None)
    if created_or_mod is None or created_or_mod <= 0:
        created_or_mod = st.st_mtime
    now_value = time.time() if now_ts is None else now_ts
    return max(0.0, (now_value - float(created_or_mod)) / 86400.0)


def is_excluded_app(
    app_path,
    config,
    launchagent_apps,
    now_ts=None,
    *,
    launchd_bundle_ids=None,
    tcc_bundle_ids=None,
    tcc_app_paths=None,
    running_apps=None,
):
    norm_app = os.path.normcase(normalize_app_path(app_path))
    app_name = os.path.basename(app_path)

    if app_name.startswith("."):
        return True

    excluded_dirs = config.get("excluded_app_dirs", DEFAULT_EXCLUDED_APP_DIRS)
    if isinstance(excluded_dirs, (list, tuple)):
        for raw_dir in excluded_dirs:
            norm_dir = os.path.normcase(normalize_app_path(os.path.expanduser(str(raw_dir))))
            if norm_app == norm_dir or norm_app.startswith(norm_dir + os.sep):
                return True

    ignored_apps = config.get("ignored_apps", [])
    if isinstance(ignored_apps, (list, tuple)):
        for ignored in ignored_apps:
            ignored_str = str(ignored)
            if app_name == ignored_str:
                return True
            if os.path.normcase(normalize_app_path(os.path.expanduser(ignored_str))) == norm_app:
                return True

    if norm_app in launchagent_apps:
        return True

    if running_apps and norm_app in running_apps:
        return True

    bundle_info = _load_bundle_info(app_path)
    bundle_id = str(bundle_info.get("CFBundleIdentifier") or "").strip().lower()

    ignored_bundle_ids = config.get("ignored_bundle_ids", [])
    if bundle_id and isinstance(ignored_bundle_ids, (list, tuple)):
        if bundle_id in {str(item).strip().lower() for item in ignored_bundle_ids}:
            return True

    if bundle_id and launchd_bundle_ids and bundle_id in launchd_bundle_ids:
        return True

    if is_background_only_bundle(app_path, info=bundle_info):
        return True

    if has_system_extensions(app_path):
        return True

    if config.get("exclude_permission_apps", True):
        has_tcc_grant = bool(
            (bundle_id and tcc_bundle_ids and bundle_id in tcc_bundle_ids)
            or (tcc_app_paths and norm_app in tcc_app_paths)
        )
        if has_tcc_grant:
            user_apps_dir = os.path.normcase(normalize_app_path(os.path.expanduser("~/Applications")))
            in_user_apps = norm_app.startswith(user_apps_dir + os.sep)
            if in_user_apps or is_agent_ui_bundle(app_path, info=bundle_info):
                return True

    min_age_days = float(config.get("app_min_age_days", DEFAULT_APP_MIN_AGE_DAYS))
    if min_age_days > 0:
        age = bundle_age_days(app_path, now_ts=now_ts)
        if age is not None and age < min_age_days:
            return True

    return False

def load_custom_whitelist():
    data = read_json_file(WHITELIST_PATH)
    if data is None:
        data = read_json_file(os.path.join(BASE_DIR, "custom_whitelist.json"))
    if data is not None:
        import time
        if isinstance(data, list):
            return {app: time.time() for app in data}
        if isinstance(data, dict):
            return data
    return {}

def normalize_app_path(path):
    return os.path.realpath(os.path.abspath(path))

def load_app_usage():
    data = read_json_file(APP_USAGE_PATH)
    if not isinstance(data, dict):
        return {}

    normalized = {}
    for path, timestamp in data.items():
        try:
            normalized[normalize_app_path(path)] = float(timestamp)
        except (TypeError, ValueError):
            continue
    return normalized

def load_audit_cache():
    data = read_json_file(APP_AUDIT_CACHE_PATH)
    return data if isinstance(data, dict) else {}


def get_last_used_many(apps, app_usage, cache, timeout, command_runner=subprocess.run):
    """Resolve Spotlight metadata in one bounded subprocess, preserving input order."""
    resolved = {}
    spotlight_datetimes = {}
    spotlight_apps = list(apps)

    if spotlight_apps and timeout > 0:
        try:
            result = command_runner(
                ["mdls", "-raw", "-name", "kMDItemLastUsedDate", *spotlight_apps],
                text=True,
                capture_output=True,
                check=False,
                timeout=timeout,
            )
            # mdls separates raw values for multiple paths with NUL bytes.
            output = (result.stdout or "").replace("\0", "\n")
            lines = [line.strip().replace('"', "") for line in output.splitlines()]
            if result.returncode == 0 and len(lines) == len(spotlight_apps):
                for app, value in zip(spotlight_apps, lines):
                    if value and value != "(null)":
                        try:
                            try:
                                last_used = datetime.strptime(value, "%Y-%m-%d %H:%M:%S %z")
                                last_used = last_used.astimezone().replace(tzinfo=None)
                            except ValueError:
                                last_used = datetime.strptime(value[:10], "%Y-%m-%d")
                            spotlight_datetimes[app] = last_used
                            date_text = value[:10]
                            resolved[app] = ((datetime.now() - last_used).days, date_text)
                            cache[normalize_app_path(app)] = date_text
                        except ValueError:
                            pass
        except (OSError, subprocess.SubprocessError):
            pass

    for app in apps:
        usage_timestamp = app_usage.get(normalize_app_path(app))
        usage_dt = None
        if usage_timestamp is not None:
            try:
                usage_dt = datetime.fromtimestamp(usage_timestamp)
            except (TypeError, ValueError, OverflowError):
                usage_dt = None

        spotlight_dt = spotlight_datetimes.get(app)

        if usage_dt is not None and (spotlight_dt is None or usage_dt >= spotlight_dt):
            resolved[app] = (
                (datetime.now() - usage_dt).days,
                usage_dt.strftime("%Y-%m-%d") + " (observed)",
            )
        elif spotlight_dt is not None:
            pass
        else:
            cached = cache.get(normalize_app_path(app))
            if isinstance(cached, str) and cached and cached != "Unknown":
                try:
                    last_used = datetime.strptime(cached[:10], "%Y-%m-%d")
                    resolved[app] = ((datetime.now() - last_used).days, cached[:10])
                    continue
                except ValueError:
                    pass
            resolved[app] = (None, "Unknown")
    return resolved

def get_active_extensions(timeout=COMMAND_TIMEOUT_SECONDS, command_runner=subprocess.run):
    try:
        result = command_runner(
            ["pluginkit", "-m", "-v", "-p", "com.apple.Safari.extension"],
            text=True,
            capture_output=True,
            check=False,
            timeout=max(0.1, timeout),
        )
        output = result.stdout if result.returncode == 0 else ""
        return list(set(line.split("/Applications/")[1].split(".app")[0] + ".app" 
                        for line in output.splitlines() if "/Applications/" in line))
    except (OSError, subprocess.SubprocessError):
        return []


def discover_apps(roots=None, deadline=None, now_fn=time.monotonic):
    """Find application bundles with a bounded two-level directory walk."""
    roots = roots or ["/Applications", os.path.expanduser("~/Applications")]
    apps = []
    for root in roots:
        if deadline is not None and now_fn() >= deadline:
            break
        try:
            with os.scandir(root) as entries:
                first_level = list(entries)
        except OSError:
            continue
        for entry in first_level:
            if deadline is not None and now_fn() >= deadline:
                return apps
            if entry.name.startswith("."):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if entry.name.endswith(".app"):
                apps.append(entry.path)
                continue
            try:
                with os.scandir(entry.path) as children:
                    for child in children:
                        if deadline is not None and now_fn() >= deadline:
                            return apps
                        if child.name.startswith("."):
                            continue
                        if child.name.endswith(".app") and child.is_dir(follow_symlinks=False):
                            apps.append(child.path)
            except OSError:
                continue
    return apps

def get_stale_apps(now_fn=time.monotonic):
    started = now_fn()
    deadline = started + AUDIT_BUDGET_SECONDS
    extensions = get_active_extensions(
        timeout=min(COMMAND_TIMEOUT_SECONDS, max(0.1, deadline - now_fn()))
    )
    apps_raw = discover_apps(deadline=deadline, now_fn=now_fn)
    
    config = load_config(BASE_DIR)
    STALE_LIMIT = config.get("stale_days_limit", 90)
    KEEP_LIMIT = config.get("keep_days_limit", 60)
    handoff_app = get_handoff_app(config)
    handoff_app_name = handoff_app if handoff_app.endswith(".app") else f"{handoff_app}.app"
    
    custom_whitelist = load_custom_whitelist()
    launchagent_apps, launchd_bundle_ids = launchd_referenced_apps()
    tcc_bundle_ids, tcc_app_paths = (
        tcc_granted_clients() if config.get("exclude_permission_apps", True) else (set(), set())
    )
    active_running_apps = running_app_paths(
        timeout=min(COMMAND_TIMEOUT_SECONDS, max(0.1, deadline - now_fn()))
    )
    app_usage = load_app_usage()
    cache = load_audit_cache()
    remaining = max(0.0, deadline - now_fn())
    last_used_by_app = get_last_used_many(apps_raw, app_usage, cache, remaining)
    atomic_write_json(APP_AUDIT_CACHE_PATH, cache)
    stale = []
    for app in apps_raw:
        app_name = os.path.basename(app)
        if app_name in WHITELIST: continue
        if app_name == handoff_app_name: continue
        if any(ext in app for ext in extensions): continue
        if ".Trash" in app: continue
        if "localized" in app: continue 
        if "Xcode.app" in app: continue
        if is_excluded_app(
            app,
            config,
            launchagent_apps,
            launchd_bundle_ids=launchd_bundle_ids,
            tcc_bundle_ids=tcc_bundle_ids,
            tcc_app_paths=tcc_app_paths,
            running_apps=active_running_apps,
        ):
            continue
        
        last_used_days, date_str = last_used_by_app.get(app, (None, "Unknown"))
        if last_used_days is None:
            last_used_days = STALE_LIMIT + 1

        if app in custom_whitelist:
            keep_entry = parse_keep_entry(custom_whitelist[app])
            if not keep_entry:
                continue
            keep_time = keep_entry["kept_at"]
            keep_delay_days = get_keep_delay_days(config, keep_entry["keep_count"])
            time_since_keep = (time.time() - keep_time) / 86400.0

            if time_since_keep > keep_delay_days and last_used_days > KEEP_LIMIT:
                # App kept over KEEP_LIMIT days ago and still unused
                pass
            else:
                continue
                
        if last_used_days > STALE_LIMIT:
            if date_str == "Unknown":
                stale.append(f"{app}|Unknown")
            else:
                stale.append(f"{app}|{date_str}")
                
    return stale

if __name__ == "__main__":
    # Just print the paths for the interactive script to consume
    print("\n".join(get_stale_apps()))
