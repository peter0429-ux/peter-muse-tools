"""MakerWorld 的分区请求。登录授权只发送到本站固定下载接口。"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__, makerworld_file

API = {"cn": "api.bambulab.cn", "global": "api.bambulab.com"}
_CDN = {"cn": ("bblmw.cn", "bambulab.cn", "makerworld.com.cn"),
        "global": ("bblmw.com", "bambulab.com", "makerworld.com")}
_JSON_LIMIT = 16 * 1024 * 1024


class MakerWorldError(ValueError):
    """可直接展示给用户的错误，不包含请求头、下载地址或上游响应正文。"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib 的默认行为可能把原请求的 Authorization 一起转发出去。
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def setting(cfg: dict, key: str, default: int, maximum: int) -> int:
    value = (cfg.get("makerworld") or {}).get(key, default)
    if type(value) is not int or not 1 <= value <= maximum:
        raise MakerWorldError(f"配置 makerworld.{key} 应为 1 到 {maximum} 之间的整数。")
    return value


def _http_error(code: int) -> MakerWorldError:
    if code in (401, 403):
        message = "访问受限，请核实对应站点的登录授权、模型下载权限和验证要求。"
    elif code == 404:
        message = "未找到模型或打印配置，请核实站点和编号，模型可能已下架。"
    elif code == 429:
        message = "请求过于频繁，请稍后再试。"
    elif 300 <= code < 400:
        message = "服务返回了重定向，已停止请求，请检查站点或登录状态。"
    else:
        message = "请求失败，请稍后重试。"
    return MakerWorldError(f"MakerWorld HTTP {code}，{message}")


@contextmanager
def _open(cfg: dict, url: str, *, token: str = "", binary: bool = False):
    timeout = setting(cfg, "timeout_s", 30, 300)
    headers = {"User-Agent": f"bambu-muse/{__version__}",
               "Accept": "*/*" if binary else "application/json", "Accept-Encoding": "identity"}
    try:
        request = urllib.request.Request(url, headers=headers)
        if token:
            request.add_unredirected_header("Authorization", "Bearer " + token)
        opener = urllib.request.build_opener(_NoRedirect())
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                raise _http_error(response.status)
            yield response
    except MakerWorldError:
        raise
    except urllib.error.HTTPError as exc:
        exc.close()
        raise _http_error(exc.code) from None
    except makerworld_file.ModelError as exc:
        raise MakerWorldError(str(exc)) from None
    except (HTTPException, OSError, ValueError) as exc:
        if isinstance(getattr(exc, "reason", exc), TimeoutError):
            raise MakerWorldError("MakerWorld 请求超时，请稍后重试。") from None
        raise MakerWorldError("MakerWorld 连接或文件读写失败，请检查网络及存储空间。") from None


def get_json(cfg: dict, region: str, path: str, *, token: str = "") -> dict:
    url = f"https://{API[region]}/v1/{path}"
    with _open(cfg, url, token=token) as response:
        raw = response.read(_JSON_LIMIT + 1)
    if len(raw) > _JSON_LIMIT:
        raise MakerWorldError("MakerWorld 返回的模型信息过大。")
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise MakerWorldError("MakerWorld 未返回有效数据，请检查网络、登录或站点验证要求。") from None
    if not isinstance(body, dict) or body.get("error") or body.get("code") not in (0, "0", None):
        raise MakerWorldError("MakerWorld 未接受请求，请核实模型、站点和账号权限。")
    return body


def _read_token(cfg: dict, region: str) -> str:
    key = region + "_token_file"
    filename = (cfg.get("makerworld") or {}).get(key)
    if not filename:
        raise MakerWorldError(f"MakerWorld 下载需要登录授权，请在服务端设置 makerworld.{key} 指向该站点的授权文件。"
                              "请勿把令牌发到对话中。")
    try:
        path = Path(filename).expanduser()
        if not path.is_absolute() or not path.is_file():
            raise OSError
        with path.open("rb") as f:
            raw = f.read(16385)
        if len(raw) <= 16384 and re.fullmatch(rb"[a-zA-Z0-9._~+/=-]+", raw.strip()):
            return raw.strip().decode("ascii")
    except (TypeError, ValueError, OSError, RuntimeError):
        pass
    raise MakerWorldError(f"请检查服务端 makerworld.{key} 的绝对路径、可读权限及令牌格式。")


def _file_url(url, region: str) -> str:
    if isinstance(url, str) and len(url) <= 16384 and not re.search(r"[\x00-\x20\x7f-\xff\\]", url) and url.isascii():
        try:
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            if (parsed.scheme == "https" and parsed.username is None and parsed.port in (None, 443)
                    and not parsed.fragment and re.fullmatch(r"[a-z0-9.-]+", host)
                    and any(host == root or host.endswith("." + root) for root in _CDN[region])):
                return url
        except ValueError:
            pass
    raise MakerWorldError("MakerWorld 未提供本站可信的 3MF 下载地址，请核实下载权限或站点接口。")


def download(cfg: dict, *, region: str, design_id: int, instance_id: int, max_bytes: int) -> dict:
    ticket = get_json(cfg, region, f"design-service/instance/{instance_id}/f3mf?type=download",
                      token=_read_token(cfg, region))
    url = _file_url(ticket.get("url"), region)
    # 使用全新、无授权头的请求读取临时文件，签名 URL 不写入回执或日志。
    with _open(cfg, url, binary=True) as response:
        length = response.headers.get("Content-Length")
        if length is not None and not re.fullmatch(r"[0-9]{1,16}", length):
            raise MakerWorldError("MakerWorld 返回的文件长度无效。")
        return makerworld_file.save_model(response, source=region, design_id=design_id,
                                         instance_id=instance_id, max_bytes=max_bytes,
                                         expected_size=int(length) if length is not None else None)
