import os
import re
import socket
import ssl
import smtplib
import time
import email.policy
from email.mime.text import MIMEText
from typing import Optional, List, Tuple
import pandas as pd
from logger_util import logger


def _ipv4_socket(host: str, port: int, timeout: Optional[float]) -> socket.socket:
    """只走 IPv4 建立連線(某些網路的 IPv6 路徑會在連線建立後中斷)。"""
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    last_error: Optional[OSError] = None
    for af, socktype, proto, _canonname, sa in infos:
        sock = socket.socket(af, socktype, proto)
        if timeout is not None:
            sock.settimeout(timeout)
        try:
            sock.connect(sa)
            return sock
        except OSError as e:
            last_error = e
            sock.close()
    raise last_error or OSError(f"無法連線到 {host}:{port}")


class _SMTP4(smtplib.SMTP):
    """強制 IPv4 的 STARTTLS 變體。"""

    def _get_socket(self, host, port, timeout):
        return _ipv4_socket(host, port, timeout)


class _SMTP4SSL(smtplib.SMTP_SSL):
    """強制 IPv4 的隱含 SSL 變體。"""

    def _get_socket(self, host, port, timeout):
        new_socket = _ipv4_socket(host, port, timeout)
        return self.context.wrap_socket(new_socket, server_hostname=self._host)


def _clean_credentials(user: str, password: str) -> Tuple[str, str]:
    """去除複製貼上時多餘的空白。

    App Password 在 Google 畫面上是 'abcd efgh ijkl mnop' 形式,
    直接貼上會導致登入失敗,這裡自動壓掉空格。
    """
    cleaned_user = user.strip()
    cleaned_pass = password.strip()
    compact = re.sub(r"\s+", "", cleaned_pass)
    if compact != cleaned_pass and re.fullmatch(r"[A-Za-z0-9]{16}", compact):
        logger.warning("偵測到 App Password 含空格,已自動移除空格後再登入")
        cleaned_pass = compact
    return cleaned_user, cleaned_pass


def _smtp_candidates() -> List[Tuple[str, int, str]]:
    """回傳 [(host, port, mode)] 依序嘗試。mode: starttls | ssl | plain

    預設先試 587+STARTTLS,失敗再試 465+隱含 SSL(有些網路只擋其中一種)。
    可用 SMTP_HOST / SMTP_PORT / SMTP_SECURITY 覆寫。
    """
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port_env = os.environ.get("SMTP_PORT", "").strip()
    mode_env = os.environ.get("SMTP_SECURITY", "").strip().lower()

    candidates: List[Tuple[str, int, str]] = []
    if port_env:
        port = int(port_env)
        mode = mode_env or ("ssl" if port == 465 else "starttls")
        candidates.append((host, port, mode))
    elif mode_env:
        candidates.append((host, 465 if mode_env == "ssl" else 587, mode_env))
    else:
        candidates.append((host, 587, "starttls"))
        candidates.append((host, 465, "ssl"))
    return candidates


def _force_ipv4() -> bool:
    """SMTP_FORCE_IPV4=true 時只走 IPv4(繞過壞掉的 IPv6 路徑)。"""
    return os.environ.get("SMTP_FORCE_IPV4", "false").strip().lower() == "true"


def _authenticate(client: smtplib.SMTP, user: str, password: str) -> None:
    """用單一且格式正確的 AUTH 機制登入。

    不可直接用 smtplib 的 login(): 它在 PLAIN 失敗後會自動 fallback 到 LOGIN,
    並送出 "AUTH LOGIN <base64(username)>" 這種帶 initial-response 的單段式指令。
    Gmail 對這種格式的回應是直接關閉連線,於是真正的錯誤(535 密碼錯誤)會被
    掩蓋成 SMTPServerDisconnected("Connection unexpectedly closed")。
    這裡明確指定機制,PLAIN 用標準 initial-response,LOGIN 用標準兩段式。
    """
    client.user = user
    client.password = password

    features = getattr(client, "esmtp_features", None)
    advertised = features.get("auth", "").split() if isinstance(features, dict) else []
    mechanisms = [m for m in ("PLAIN", "LOGIN", "CRAM-MD5") if m in advertised]
    if not mechanisms:
        raise smtplib.SMTPNotSupportedError(
            f"SMTP 伺服器未提供可用的 AUTH 機制(廣告: {advertised})"
        )

    for mechanism in mechanisms:
        try:
            if mechanism == "PLAIN":
                client.auth("PLAIN", client.auth_plain, initial_response_ok=True)
            elif mechanism == "CRAM-MD5":
                client.auth("CRAM-MD5", client.auth_cram_md5, initial_response_ok=False)
            else:
                client.auth("LOGIN", client.auth_login, initial_response_ok=False)
            return
        except smtplib.SMTPAuthenticationError:
            # 同一組憑證換機制也沒用,直接往外丟讓上層回報
            raise

    raise smtplib.SMTPException("沒有可用的 SMTP 認證機制")


def _connect_and_login(
    user: str, password: str, timeout: int = 30, retries: int = 2
) -> smtplib.SMTP:
    """依序嘗試各 SMTP 組態,全部失敗才丟例外。

    連線層級的錯誤(例如伺服器突然關閉連線)會在同一組態重試,
    憑證錯誤則不重試也不換埠,直接回報。
    """
    errors: List[str] = []
    user, password = _clean_credentials(user, password)
    auth_failed = False

    for host, port, mode in _smtp_candidates():
        for attempt in range(1, retries + 1):
            logger.info(
                f"smtp connecting {host}:{port} mode={mode} attempt={attempt}/{retries}"
            )
            client: Optional[smtplib.SMTP] = None
            try:
                ipv4 = _force_ipv4()
                if mode == "ssl":
                    client_cls = _SMTP4SSL if ipv4 else smtplib.SMTP_SSL
                    client = client_cls(
                        host, port, timeout=timeout, context=ssl.create_default_context()
                    )
                else:
                    client_cls = _SMTP4 if ipv4 else smtplib.SMTP
                    client = client_cls(host, port, timeout=timeout)

                client.ehlo()
                if mode == "starttls":
                    client.starttls(context=ssl.create_default_context())
                    client.ehlo()
                _authenticate(client, user, password)
                logger.info(f"smtp login ok {host}:{port} mode={mode}")
                return client
            except smtplib.SMTPAuthenticationError as e:
                # 憑證錯誤,重試與換埠都救不了,直接回報
                errors.append(f"{host}:{port}({mode}) auth: {e}")
                logger.error(f"smtp auth failed {host}:{port} mode={mode}: {e}")
                if client is not None:
                    try:
                        client.close()
                    except Exception:  # noqa: BLE001
                        pass
                auth_failed = True
                break
            except Exception as e:
                errors.append(f"{host}:{port}({mode}) {type(e).__name__}: {e}")
                logger.warning(
                    f"smtp failed {host}:{port} mode={mode} attempt={attempt}: {e}"
                )
                if client is not None:
                    try:
                        client.close()
                    except Exception:  # noqa: BLE001
                        pass
                if attempt < retries:
                    time.sleep(3)

        if auth_failed:
            break

    hint = "請確認 EMAIL_PASS 為 Gmail App Password(16 碼),不是帳號密碼。"
    raise RuntimeError("SMTP 連線/登入失敗: " + " | ".join(errors) + " || " + hint)


def run_send_email(
    new_rows=None,
    year_rows: Optional[List[Tuple[int, int, str, str]]] = None,
    year_changed: bool = False,
    year_error: Optional[str] = None,
) -> None:
    try:
        has_change = (
            (new_rows is not None and len(new_rows) > 0)
            or year_changed
            or year_error is not None
        )
        logger.info(f"start send email has_change={has_change} year_error={year_error is not None}")

        for required in ("EMAIL_USER", "EMAIL_PASS", "EMAIL_TO"):
            if not os.environ.get(required, "").strip():
                raise ValueError(f"環境變數 {required} 未設定或為空值,無法寄信")

        sender, password = _clean_credentials(
            os.environ["EMAIL_USER"], os.environ["EMAIL_PASS"]
        )
        recipients = [
            addr.strip()
            for addr in os.environ["EMAIL_TO"].split(",")
            if addr.strip()
        ]

        if not recipients:
            raise ValueError("EMAIL_TO 解析後沒有有效收件人")

        logger.info(f"recipients count={len(recipients)}")

        body = ""

        if year_error:
            body += "\n     ⚠ 年度清單解析失敗\n"
            body += "===============================\n"
            body += "本次未取得年度清單，例外資訊如下：\n\n"
            body += year_error
            body += "\n"

        body += "\n     全國路名最新2年度列表\n"
        body += "===============================\n"
        # 只取year_rows前 2 筆，避免輸出過長
        if year_rows:
            for ad, roc, name, url in year_rows[:2]:
                body += f"{name}  {url}\n"
        else:
            body += "(本次未取得年度清單)\n"

        if year_changed:
            body += "⚠ 年度列表已更新(本次新增/異動年度檔案)\n"

        body += "\n      路名異動比對結果\n"
        body += "===============================\n"
        if new_rows is not None and len(new_rows) > 0:
            body += f"\n新增資料筆數：{len(new_rows)} 筆\n"
            body += new_rows[["city", "site_id", "road"]].to_csv(index=False)
            logger.info(f"email body includes {len(new_rows)} added rows")
        elif year_changed:
            body += "本次 CSV 比對無新增路名，但上方年度列表有異動。"
            logger.info("email body indicates year list changed without csv changes")
        else:
            body += "本次比對無異動。"
            logger.info("email body indicates no changes")

        body += "\n\n"

        if new_rows is not None and len(new_rows) > 0:
            subject = f"[全國路名監控通知][有異動]新增筆數:{len(new_rows)}"
        elif year_changed:
            subject = "[全國路名監控通知][有異動-年度列表]"
        elif year_error:
            subject = "[全國路名監控通知][⚠ 年度清單解析失敗]"
        else:
            subject = "[全國路名監控通知][無異動]"

        msg = MIMEText(body, _charset="utf-8", policy=email.policy.default)
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = ", ".join(recipients)

        if has_change:
            msg["Importance"] = "High"
            msg["X-Priority"] = "1"
            msg["X-MSMail-Priority"] = "High"
            logger.info("email headers set to High importance")

        timeout = int(os.environ.get("SMTP_TIMEOUT", "30"))
        with _connect_and_login(sender, password, timeout=timeout) as smtp:
            smtp.send_message(msg, to_addrs=recipients)

        logger.info("email sent")

    except Exception as e:

        logger.exception(f"email failed: {e}")

        raise


if __name__ == "__main__":
    run_send_email()
