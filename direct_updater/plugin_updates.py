"""Generic update pipeline; the updater itself receives no special treatment."""

import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .github_releases import CACHE_SECONDS, GitHub, compatible_releases
from .installed_plugins import installed_plugins
from .package_validation import stage_download
from .state import State
from .tls import github_ssl_context
from .versions import Version
from .release_selection import identity, release_option
from .source_discovery import SourceDiscovery
from .find_plugins import Finder
from .security_staging import SecurityStaging


class Updater:
    def __init__(self, plugins, settings, runtime):
        self.plugins = Path(plugins)
        self.state = State(settings)
        self.github = GitHub(self.state)
        self.staging = Path(runtime) / "staged"
        self.security = SecurityStaging(self.plugins, self.staging, self.state)
        self.operation = threading.RLock()
        self.discovery = SourceDiscovery(self.state, self.github)
        self.catalogues = {}
        self.finder = Finder(self)

    def plugin_security(self, identifier):
        from .capabilities import scan_installed, with_manifest

        with self.operation:
            plugin = self.plugin(identifier)
            facts = plugin.get("security")
            if facts is not None:
                facts["capabilities"] = with_manifest(
                    scan_installed(self.plugins / plugin["id"]), facts
                )
                candidate = self.security.preview(plugin, facts)
                if candidate:
                    facts["candidate"] = candidate
            return facts

    def list_plugins(self):
        result = installed_plugins(self.plugins)
        names = [plugin["name"] for plugin in result]
        for plugin in result:
            self.discovery.decorate(plugin, unique=names.count(plugin["name"]) == 1)
        return result

    def plugin(self, identifier):
        matches = [item for item in self.list_plugins() if item["id"] == identifier]
        if len(matches) != 1 or not matches[0]["valid_identity"]:
            raise ValueError("Installed plugin identity unavailable")
        if sum(item["name"] == matches[0]["name"] for item in self.list_plugins()) != 1:
            raise ValueError("Duplicate installed plugin identity")
        return matches[0]

    def check(self, refresh=False, on_result=None):
        with self.operation:
            results = self.list_plugins()
            self.discovery.github = self.github
            # Check confident cached/local matches before slower manifest lookups
            # and the small automatic search budget for unresolved plugins.
            self.discovery.link(results, lightweight=True)
            checked = self._check_sources(results, refresh, on_result)
            self.discovery.link(results)
            self._check_sources(
                [plugin for plugin in results if plugin["id"] not in checked], refresh, on_result
            )
            self.discovery.suggest(results, on_result)
            return results

    def _fetch_manifest_releases(self, plugin, refresh=False):
        url = plugin.get("update_manifest")
        if not url:
            return []
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname
        cache_key = "manifest:" + url
        cached = self.state.get("cache", cache_key)
        now = time.time()
        if cached and now - cached.get("time", 0) < (60 if refresh else CACHE_SECONDS):
            data = cached.get("data")
        else:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Decky-Direct-Updater/0.1", "Accept": "application/json"},
            )
            opener = urllib.request.build_opener(
                urllib.request.HTTPSHandler(context=github_ssl_context())
            )
            with opener.open(req, timeout=20) as resp:
                data = json.loads(resp.read(1024 * 1024).decode("utf-8"))
            self.state.put("cache", cache_key, {"time": now, "data": data})
        if not isinstance(data, dict):
            raise ValueError("Invalid update manifest")
        ver = str(data.get("version") or "").strip()
        artifact = str(data.get("artifact") or "").strip()
        sha256 = str(data.get("sha256") or "").strip().lower()
        if not ver or not artifact:
            raise ValueError("Incomplete update manifest")
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("Update manifest is missing a valid SHA-256 digest")
        art_parsed = urllib.parse.urlsplit(artifact)
        if (
            art_parsed.scheme != "https"
            or art_parsed.username
            or art_parsed.password
            or art_parsed.port not in (None, 443)
            or art_parsed.hostname != host
        ):
            raise ValueError("Manifest artifact URL must use HTTPS on the manifest host")
        asset_name = Path(art_parsed.path).name or f"{plugin['id']}.zip"
        return [
            {
                "id": f"manifest-{ver}",
                "tag_name": ver,
                "prerelease": False,
                "draft": False,
                "repository": plugin["source"],
                "manifest_host": host,
                "notes": f"Published via {host} update manifest.",
                "notes_truncated": False,
                "release_url": url,
                "assets": [
                    {
                        "id": f"manifest-asset-{ver}",
                        "name": asset_name,
                        "browser_download_url": artifact,
                        "size": None,
                        "digest": f"sha256:{sha256}",
                    }
                ],
            }
        ]

    def _check_sources(self, plugins, refresh, on_result):
        groups = {}
        manifest_plugins = []
        for plugin in plugins:
            if plugin.get("update_manifest") and not self.discovery.association(plugin):
                manifest_plugins.append(plugin)
            elif plugin["source"]:
                groups.setdefault(plugin["source"].lower(), []).append(plugin)
        with ThreadPoolExecutor(max_workers=3) as pool:
            pending = {
                pool.submit(self.github.releases, group[0]["source"], refresh, plugins=group): group
                for group in groups.values()
            }
            for plugin in manifest_plugins:
                pending[pool.submit(self._fetch_manifest_releases, plugin, refresh)] = [plugin]
            for future in as_completed(pending):
                group = pending[future]
                try:
                    releases = future.result()
                    for plugin in group:
                        plugin.update(self.resolve(plugin, releases))
                except (ValueError, OSError, ImportError) as error:
                    for plugin in group:
                        plugin.update(status="error", error=str(error))
                if on_result:
                    for plugin in group:
                        on_result(dict(plugin))
        checked = {plugin["id"] for group in groups.values() for plugin in group}
        checked.update(plugin["id"] for plugin in manifest_plugins)
        return checked

    def resolve(self, plugin, releases):
        if not releases:
            return {"status": "no_release"}
        try:
            installed = Version(plugin["version"])
        except ValueError:
            return {"status": "version_unavailable"}
        choices, ambiguous = compatible_releases(plugin, releases)
        if not choices:
            return {"status": "ambiguous" if ambiguous else "no_compatible_release"}
        version, release, asset = choices[0]
        return {
            "status": "update" if version > installed else "current",
            "latest": version.text,
            "release_notes": {
                key: release.get(key) for key in ("notes", "notes_truncated", "release_url")
            },
            "release_id": release["id"],
            "asset_id": asset["id"],
            "source": release.get("repository", plugin.get("source")),
        }

    def search(self, identifier):
        with self.operation:
            self.discovery.github = self.github
            return self.discovery.search(self.plugin(identifier), force=True)

    def verify_source(self, identifier, value):
        with self.operation:
            self.discovery.github = self.github
            return self.discovery.verify(self.plugin(identifier), value)

    def confirm(self, identifier, source):
        with self.operation:
            self.discovery.confirm(self.plugin(identifier), source)
            self.catalogues.pop(identifier, None)
            return True

    def list_releases(self, identifier, cursor=None):
        with self.operation:
            plugin = self.plugin(identifier)
            if not plugin["source"]:
                raise ValueError("No confirmed GitHub source")
            catalogue = self.catalogues.get(identifier)
            if cursor is None:
                catalogue = {"identity": identity(plugin), "cursors": {}, "selections": {}}
                self.catalogues[identifier] = catalogue
                after = None
            else:
                if (
                    not isinstance(cursor, str)
                    or not catalogue
                    or catalogue["identity"] != identity(plugin)
                    or cursor not in catalogue["cursors"]
                ):
                    raise ValueError("Release list changed; reopen the version selector")
                after = catalogue["cursors"][cursor]
            if plugin.get("update_manifest") and not self.discovery.association(plugin):
                page = {"releases": self._fetch_manifest_releases(plugin), "next": None}
            else:
                page = self.github.release_page(plugin["source"], after)
            options = []
            for release in page["releases"]:
                option = release_option(plugin, release)
                options.append(option)
                catalogue["selections"][release["id"]] = {"after": after, "release": release}
            next_cursor = None
            if page["next"] and page["next"] != after:
                next_cursor = os.urandom(24).hex()
                catalogue["cursors"][next_cursor] = page["next"]
            return {
                "releases": options,
                "next_cursor": next_cursor,
                "installed_version": plugin["version"],
            }

    def stage_release(self, identifier, release_id, asset_id, confirm_downgrade=False):
        with self.operation:
            plugin = self.plugin(identifier)
            catalogue = self.catalogues.get(identifier)
            if not isinstance(release_id, (str, int)) or not isinstance(asset_id, (str, int)):
                raise ValueError("Invalid release selection")
            if not catalogue or catalogue["identity"] != identity(plugin):
                raise ValueError("Plugin or source changed; reopen the version selector")
            selection = catalogue["selections"].get(release_id)
            if not selection:
                raise ValueError("Choose a release from this plugin's version selector")
            if plugin.get("update_manifest") and not self.discovery.association(plugin):
                page = {
                    "releases": self._fetch_manifest_releases(plugin, refresh=True),
                    "next": None,
                }
            else:
                page = self.github.release_page(plugin["source"], selection["after"], refresh=True)
            matches = [item for item in page["releases"] if item["id"] == release_id]

            # Cosmetic note edits cannot change the chosen package or invalidate consent.
            def install_metadata(release):
                return {
                    key: value
                    for key, value in release.items()
                    if key not in {"notes", "notes_truncated", "release_url"}
                }

            if len(matches) != 1 or install_metadata(matches[0]) != install_metadata(
                selection["release"]
            ):
                raise ValueError("Release metadata changed; reopen the version selector")
            release = matches[0]
            option = release_option(plugin, release)
            if not option["installable"] or option["asset_id"] != asset_id:
                raise ValueError(option["reason"] or "Selected asset changed")
            if option["downgrade"] and confirm_downgrade is not True:
                raise ValueError("Confirm the installed and selected versions before downgrading")
            choices, _ = compatible_releases(plugin, [release], allow_prerelease=True)
            staged = stage_download(
                choices[0][2],
                release.get("repository", plugin["source"]),
                plugin["name"],
                option["version"],
                self.staging,
                plugin["id"],
                expected_package_name=plugin["package_name"],
                capability_cache=self.state,
                allowed_host=release.get("manifest_host"),
            )
            staged["install_type"] = "downgrade" if option["downgrade"] else "update"
            return self.security.register(staged, updating=True)

    def stage(self, identifier, release_id, asset_id):
        with self.operation:
            plugin = self.plugin(identifier)
            source = plugin["source"]
            if not source:
                raise ValueError("No confirmed GitHub source")
            # Cached GitHub metadata already binds the asset to this confirmed source.
            # The download is still checked for exact identity, version and digest.
            if plugin.get("update_manifest") and not self.discovery.association(plugin):
                releases = self._fetch_manifest_releases(plugin)
            else:
                releases = self.github.releases(source, plugins=[plugin])
            selected = self.resolve(plugin, releases)
            if (
                selected["status"] != "update"
                or selected["release_id"] != release_id
                or selected["asset_id"] != asset_id
            ):
                raise ValueError("Selected update changed; check for updates again")
            release = next(item for item in releases if item["id"] == release_id)
            asset = next(item for item in release["assets"] if item["id"] == asset_id)
            staged = stage_download(
                asset,
                release.get("repository", source),
                plugin["name"],
                selected["latest"],
                self.staging,
                plugin["id"],
                expected_package_name=plugin["package_name"],
                capability_cache=self.state,
                allowed_host=release.get("manifest_host"),
            )
            return self.security.register(staged, updating=True)

    def authorize_staged(self, token, acknowledged=False):
        with self.operation:
            return self.security.authorize(token, acknowledged)

    def discard_staged(self, token):
        with self.operation:
            return self.security.discard(token)
