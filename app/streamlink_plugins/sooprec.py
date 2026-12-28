from urllib.parse import urlsplit

from streamlink.exceptions import PluginError
from streamlink.options import Arguments
from streamlink.plugin.api import validate
from streamlink.plugins.soop import Soop


class DrmProtectedError(PluginError):
    """The CLI passes these fixed codes back without exposing the player response."""

    messages = {
        "SOOPREC_DRM": "DRM 보호 방송입니다.",
        "SOOPREC_DRM_NOT_KR": "DRM 방송의 시청 지역이 제한되었습니다.",
    }


def check_drm(data):
    channel = data.get("CHANNEL") if isinstance(data, dict) else None
    if isinstance(channel, dict):
        result = channel.get("RESULT")
        if result in (-15, "-15"):
            raise DrmProtectedError("SOOPREC_DRM_NOT_KR")
        if result in (1, "1") and channel.get("DRM") in (1, "1"):
            raise DrmProtectedError("SOOPREC_DRM")
    return data


class SoopRecorder(Soop):
    """Use the configured proxy only when issuing HLS AID tokens."""

    # The built-in plugin already registers the legacy --afreeca-* aliases.
    arguments = Arguments(
        *(argument for argument in Soop.arguments if not argument.name.startswith("afreeca-"))
    )

    # Inspect both live and AID responses before the built-in schema drops DRM.
    _parse_json, *_channel_validators = Soop._schema_channel.schema
    _schema_channel = validate.Schema(
        _parse_json, validate.transform(check_drm), *_channel_validators
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._aid_proxies = dict(self.session.http.proxies)
        self.session.http.proxies.clear()
        self.session.http.trust_env = False
        # Streamlink's --http-cookie arguments otherwise apply to every host.
        cookies = self.session.http.cookies
        hosts = {urlsplit(self.url).hostname, urlsplit(self.CHANNEL_API_URL).hostname}
        for cookie in tuple(cookies):
            if cookie.domain:
                continue
            cookies.clear(cookie.domain, cookie.path, cookie.name)
            for host in hosts:
                if host:
                    cookies.set(cookie.name, cookie.value, domain=host, secure=True)

    def _get_hls_key(self, channel, broadcast, quality, pwd):
        # Metadata needs the local IP; AID issuance determines the actual HLS quality.
        self.session.http.proxies.update(self._aid_proxies)
        try:
            return super()._get_hls_key(channel, broadcast, quality, pwd)
        finally:
            self.session.http.proxies.clear()


__plugin__ = SoopRecorder
