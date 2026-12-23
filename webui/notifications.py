"""Optional SMTP alerts; credentials stay in administrator environment variables."""
import asyncio
import os
import smtplib
import ssl
import time
from email.message import EmailMessage


class MailAlerts:
    def __init__(self):
        self.queue = None
        self.last_sent = {}
        self.worker = None
        self.last_error = None

    def configured(self):
        return all(os.getenv(key) for key in ("WEBUI_SMTP_HOST", "WEBUI_SMTP_FROM", "WEBUI_SMTP_TO"))

    def emit(self, key, message):
        if not self.configured() or self.worker is None or self.queue is None:
            return
        now = time.monotonic()
        # Aggregate task failures and disk alerts, rather than mail every retry.
        if now - self.last_sent.get(key, -100000) < 1800:
            return
        try:
            self.queue.put_nowait(message)
            self.last_sent[key] = now
        except asyncio.QueueFull:
            self.last_error = "通知队列已满"

    async def start(self):
        self.queue = asyncio.Queue(maxsize=50)
        self.worker = asyncio.create_task(self._run())

    async def close(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None

    async def _run(self):
        while True:
            message = await self.queue.get()
            try:
                await asyncio.to_thread(self._send, message)
                self.last_error = None
            except Exception:
                # Never expose SMTP credentials, responses or addresses via diagnostics.
                self.last_error = "邮件发送失败，请检查 SMTP 配置与服务日志"
            finally:
                self.queue.task_done()

    @staticmethod
    def _send(message):
        mail = EmailMessage()
        mail["Subject"] = "douyin-webui 运行告警"
        mail["From"] = os.environ["WEBUI_SMTP_FROM"]
        mail["To"] = os.environ["WEBUI_SMTP_TO"]
        mail.set_content(message)
        context = ssl.create_default_context()
        host = os.environ["WEBUI_SMTP_HOST"]
        mode = os.getenv("WEBUI_SMTP_SECURITY", "starttls")
        port = int(os.getenv("WEBUI_SMTP_PORT") or ("465" if mode == "ssl" else "587"))
        if mode not in ("ssl", "starttls"):
            raise ValueError("SMTP requires TLS")
        client_type = smtplib.SMTP_SSL if mode == "ssl" else smtplib.SMTP
        options = {"context": context} if mode == "ssl" else {}
        with client_type(host, port, timeout=10, **options) as client:
            if mode == "starttls":
                client.starttls(context=context)
            user = os.getenv("WEBUI_SMTP_USER")
            if user:
                client.login(user, os.getenv("WEBUI_SMTP_PASSWORD", ""))
            client.send_message(mail)
