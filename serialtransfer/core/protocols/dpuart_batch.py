"""DPUART 多会话能力：一个文件一个会话，支持暂停某个文件后继续发送其他文件。

原有的 :class:`DpuartReceiver` 一次只处理一个会话，适合单文件或同一个会话里的
批量文件。本模块的 :class:`DpuartBatchReceiver` 能同时保留多个会话的状态：
暂停中的会话仍在内存里等待 ``RESUME``，与此同时可以接收其他会话的数据。

发送端由 :class:`DpuartBatchSender` 统一调度。它仍然只让一个会话占用串口收发，
但暂停的会话只保留线程和文件状态，不访问串口；调度器会启动下一个排队的文件。
这样不需要同时读多个会话的确认帧，也不会把 ACK 串到别的会话。
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from dataclasses import dataclass
from typing import Optional

from ..common import (
    ByteStream,
    Progress,
    ProgressCallback,
    ProgressReporter,
    TransferCancelled,
    TransferError,
    TransferResult,
    TransferTimeout,
    file_key,
    human_size,
    safe_filename,
)
from .base import TransferSession
from .dpuart import (
    DEFAULT_PACKET_SIZE,
    MULTI_SESSION_ACK,
    F_ACK,
    F_CANCEL,
    F_DATA,
    F_DONE,
    F_END,
    F_ERROR,
    F_NAK,
    F_PAUSE,
    F_PAUSE_ACK,
    F_RESUME,
    F_RESUME_ACK,
    F_START,
    F_START_ACK,
    DpuartFrameError,
    DpuartFrameIO,
    DpuartSender,
    Frame,
    _parse_start_payload,
)

#: 最后一个会话完成后，稍等片刻看是否还有下一个排队会话，避免两个会话之间
#: 接收端提前退出导致发送端重发 START。
IDLE_GRACE = 0.5

_TERMINAL_STATES = {"done", "failed", "cancelled"}


@dataclass
class _RxSession:
    """接收端保存的单个会话状态。"""

    session: int
    phase: str = "receiving"  # receiving / paused / between
    final_path: Optional[str] = None
    tmp_path: Optional[str] = None
    file_handle = None
    expected_size: int = 0
    expected_digest: str = ""
    hasher = None
    received: int = 0
    last_completed_size: int = 0
    reporter: Optional[ProgressReporter] = None


class DpuartBatchReceiver(TransferSession):
    """DPUART 多会话接收器。

    与旧的 :class:`DpuartReceiver` 的区别：

    * 暂停中的会话不必占用接收循环；其他会话的 START/DATA 仍会被正常处理；
    * 每个会话分别保存文件句柄和 SHA-256 计算状态；
    * 收到 START_ACK 时在 ``seq`` 中标记支持多会话，旧发送端会忽略这个字段。
    """

    name = "DPUART 接收"
    destination_mutable = True

    def __init__(
        self,
        stream: ByteStream,
        directory: str,
        progress: Optional[ProgressCallback] = None,
        cancel: Optional[threading.Event] = None,
        overwrite: bool = False,
        start_timeout: float = 600.0,
        idle_grace: float = IDLE_GRACE,
    ) -> None:
        super().__init__(stream, progress, cancel)
        self.directory = directory
        self.overwrite = overwrite
        self.start_timeout = max(0.0, float(start_timeout))
        self.idle_grace = max(0.0, float(idle_grace))
        self.disconnect_safe = False
        self.frame_errors = 0
        self.on_pause_ready = None
        self._io = DpuartFrameIO(stream, self.cancel)
        self._reserved_targets: set[str] = set()

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------
    def _send(self, session: int, ftype: int, seq: int = 0, value: int = 0,
              payload: bytes = b"") -> None:
        wire = _encode(ftype, session, seq, value, payload)
        self.stream.write(wire)

    def _send_error(self, session: int, message: str) -> None:
        try:
            self._send(
                session, F_ERROR,
                payload=message.encode("utf-8", errors="replace"),
            )
        except Exception:
            pass

    def _notify_pause_ready(self, ready: bool) -> None:
        callback = self.on_pause_ready
        if callback is not None:
            try:
                callback(ready)
            except Exception:
                pass

    def _refresh_disconnect_safe(self, sessions: dict[int, _RxSession]) -> None:
        """只有所有会话都处于暂停态时，接收端才允许真正断开串口。"""
        safe = bool(sessions) and all(
            item.phase == "paused" for item in sessions.values()
        )
        if safe == self.disconnect_safe:
            return
        self.disconnect_safe = safe
        self._notify_pause_ready(safe)

    def _allocate_paths(self, name: str) -> tuple[str, str]:
        """给新文件分配最终路径和临时路径，避免并发会话重名互相覆盖。"""
        name = safe_filename(name)
        stem, ext = os.path.splitext(name)
        suffix = 0
        while True:
            candidate = name if suffix == 0 else f"{stem} ({suffix}){ext}"
            final_path = os.path.join(self.directory, candidate)
            if final_path in self._reserved_targets:
                suffix += 1
                continue
            if not self.overwrite and os.path.exists(final_path):
                suffix += 1
                continue
            self._reserved_targets.add(final_path)
            return final_path, final_path + ".part"

    @staticmethod
    def _cleanup(fh, tmp: Optional[str]) -> None:
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def _drop_session(self, sessions: dict[int, _RxSession], ctx: _RxSession) -> None:
        self._cleanup(ctx.file_handle, ctx.tmp_path)
        if ctx.final_path:
            self._reserved_targets.discard(ctx.final_path)
        sessions.pop(ctx.session, None)
        self._refresh_disconnect_safe(sessions)

    # ------------------------------------------------------------------
    # 打开/完成文件
    # ------------------------------------------------------------------
    def _open_file(
        self,
        frame: Frame,
        sessions: dict[int, _RxSession],
        index: int,
    ) -> Optional[_RxSession]:
        try:
            name, digest = _parse_start_payload(frame.payload)
        except ValueError as exc:
            self._send_error(frame.session, str(exc))
            return None
        final_path, tmp_path = self._allocate_paths(name)
        try:
            file_handle = open(tmp_path, "wb")
        except OSError as exc:
            self._reserved_targets.discard(final_path)
            self._send_error(frame.session, f"无法创建文件：{exc}")
            return None
        size = int(frame.value)
        reporter = ProgressReporter(
            self.progress, size, os.path.basename(final_path),
            index=index, count=1,
        )
        reporter.update(0, "接收中", force=True)
        ctx = sessions.get(frame.session)
        if ctx is None:
            ctx = _RxSession(session=frame.session)
            sessions[frame.session] = ctx
        ctx.phase = "receiving"
        ctx.final_path = final_path
        ctx.tmp_path = tmp_path
        ctx.file_handle = file_handle
        ctx.expected_size = size
        ctx.expected_digest = digest
        ctx.hasher = hashlib.sha256()
        ctx.received = 0
        ctx.reporter = reporter
        self._refresh_disconnect_safe(sessions)
        return ctx

    def _finish_file(
        self,
        ctx: _RxSession,
        sessions: dict[int, _RxSession],
        more: bool,
        saved_files: list[str],
    ) -> None:
        final_path = ctx.final_path
        tmp_path = ctx.tmp_path
        file_handle = ctx.file_handle
        try:
            file_handle.flush()
            file_handle.close()
        except OSError as exc:
            self._send_error(ctx.session, f"写入文件失败：{exc}")
            self._drop_session(sessions, ctx)
            raise TransferError(f"写入文件失败：{exc}") from exc
        try:
            os.replace(tmp_path, final_path)
        except OSError as exc:
            self._send_error(ctx.session, f"保存文件失败：{exc}")
            self._drop_session(sessions, ctx)
            raise TransferError(f"保存文件失败：{exc}") from exc
        if final_path:
            saved_files.append(final_path)
            self._reserved_targets.discard(final_path)
        ctx.last_completed_size = ctx.expected_size
        if ctx.reporter is not None:
            ctx.reporter.update(ctx.expected_size, "完成", force=True)
        self._send(ctx.session, F_DONE, value=ctx.expected_size)
        if more:
            ctx.phase = "between"
            ctx.final_path = None
            ctx.tmp_path = None
            ctx.file_handle = None
            ctx.expected_size = 0
            ctx.expected_digest = ""
            ctx.hasher = None
            ctx.received = 0
            ctx.reporter = None
            self._refresh_disconnect_safe(sessions)
        else:
            sessions.pop(ctx.session, None)
            self._refresh_disconnect_safe(sessions)

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def run(self) -> TransferResult:
        os.makedirs(self.directory, exist_ok=True)
        waiting = ProgressReporter(self.progress, 0, "")
        waiting.update(0, "等待 DPUART 发送方…", force=True)
        sessions: dict[int, _RxSession] = {}
        saved_files: list[str] = []
        failures: list[str] = []
        had_session = False
        idle_since: Optional[float] = None
        start_wait = time.monotonic()
        try:
            while True:
                self._check_cancel()
                now = time.monotonic()
                if not sessions:
                    if had_session:
                        if idle_since is None:
                            idle_since = now
                        elif now - idle_since >= self.idle_grace:
                            break
                    elif self.start_timeout and now - start_wait > self.start_timeout:
                        raise TransferTimeout(
                            "等待 DPUART 发送方超时。\n"
                            "请在对端点击“发送 DPUART…”。"
                        )
                try:
                    frame = self._io.read_frame(0.2)
                except DpuartFrameError:
                    self.frame_errors += 1
                    continue
                if frame is None:
                    continue

                if frame.ftype == F_START:
                    had_session = True
                    idle_since = None
                    ctx = sessions.get(frame.session)
                    if ctx is not None and ctx.phase in ("receiving", "paused"):
                        # START_ACK 丢失后发送方会重发 START，不要重建文件
                        self._send(
                            frame.session, F_START_ACK,
                            seq=MULTI_SESSION_ACK,
                        )
                        continue
                    if ctx is not None:
                        # 同一会话中的下一个文件（END 的 seq=1）
                        pass
                    opened = self._open_file(frame, sessions, len(saved_files) + 1)
                    if opened is None:
                        continue
                    self._send(
                        frame.session, F_START_ACK, seq=MULTI_SESSION_ACK
                    )
                    continue

                ctx = sessions.get(frame.session)
                if ctx is None:
                    # 已取消/已完成的会话，迟到的帧直接忽略
                    continue

                if ctx.phase == "between":
                    if frame.ftype == F_END:
                        # 上一文件的 DONE 丢失时发送方会重发 END
                        self._send(
                            frame.session, F_DONE,
                            value=ctx.last_completed_size,
                        )
                    elif frame.ftype == F_CANCEL:
                        sessions.pop(ctx.session, None)
                        self._refresh_disconnect_safe(sessions)
                        if not sessions:
                            raise TransferCancelled("发送方取消了传输")
                    elif frame.ftype == F_ERROR:
                        self._send_error(frame.session, "没有正在接收的文件")
                    continue

                if ctx.phase == "paused":
                    if frame.ftype == F_RESUME:
                        self._send(
                            frame.session, F_RESUME_ACK, value=ctx.received
                        )
                        ctx.phase = "receiving"
                        self._refresh_disconnect_safe(sessions)
                        if ctx.reporter is not None:
                            ctx.reporter.update(
                                ctx.received, "继续接收…", force=True
                            )
                    elif frame.ftype == F_PAUSE:
                        self._send(
                            frame.session, F_PAUSE_ACK, value=ctx.received
                        )
                    elif frame.ftype == F_CANCEL:
                        self._drop_session(sessions, ctx)
                        if not sessions:
                            raise TransferCancelled("发送方取消了传输")
                    elif frame.ftype == F_ERROR:
                        message = _error_text(frame)
                        self._drop_session(sessions, ctx)
                        failures.append(message)
                        if not sessions:
                            raise TransferError(message)
                    elif frame.ftype == F_START:
                        self._send(
                            frame.session, F_START_ACK,
                            seq=MULTI_SESSION_ACK,
                        )
                    continue

                # phase == receiving
                if frame.ftype == F_DATA:
                    if frame.value == ctx.received:
                        payload = frame.payload
                        if ctx.received + len(payload) > ctx.expected_size:
                            self._send(
                                frame.session, F_NAK, value=ctx.received
                            )
                            continue
                        try:
                            ctx.file_handle.write(payload)
                        except OSError as exc:
                            self._send_error(
                                frame.session, f"写入文件失败：{exc}"
                            )
                            self._drop_session(sessions, ctx)
                            raise TransferError(f"写入文件失败：{exc}") from exc
                        ctx.hasher.update(payload)
                        ctx.received += len(payload)
                        if ctx.reporter is not None:
                            ctx.reporter.update(ctx.received, "接收中")
                        self._send(
                            frame.session, F_ACK, seq=frame.seq,
                            value=ctx.received,
                        )
                    elif frame.value < ctx.received:
                        # 重发的旧数据：只确认当前位置，不重复写入
                        self._send(
                            frame.session, F_ACK, seq=frame.seq,
                            value=ctx.received,
                        )
                    else:
                        self._send(
                            frame.session, F_NAK, value=ctx.received
                        )
                elif frame.ftype == F_START:
                    # START_ACK 丢失时发送方会重发 START；不要重建文件
                    self._send(
                        frame.session, F_START_ACK,
                        seq=MULTI_SESSION_ACK,
                    )
                elif frame.ftype == F_PAUSE:
                    try:
                        ctx.file_handle.flush()
                    except OSError as exc:
                        self._send_error(
                            frame.session, f"写入文件失败：{exc}"
                        )
                        self._drop_session(sessions, ctx)
                        raise TransferError(f"写入文件失败：{exc}") from exc
                    self._send(
                        frame.session, F_PAUSE_ACK, value=ctx.received
                    )
                    ctx.phase = "paused"
                    self._refresh_disconnect_safe(sessions)
                    if ctx.reporter is not None:
                        ctx.reporter.update(
                            ctx.received, "已暂停（等待发送方继续）",
                            force=True,
                        )
                elif frame.ftype == F_RESUME:
                    self._send(
                        frame.session, F_RESUME_ACK, value=ctx.received
                    )
                elif frame.ftype == F_END:
                    if (
                        frame.value != ctx.expected_size
                        or ctx.received != ctx.expected_size
                    ):
                        self._send(
                            frame.session, F_NAK, value=ctx.received
                        )
                        continue
                    if ctx.hasher.hexdigest() != ctx.expected_digest:
                        message = "文件 SHA-256 校验失败"
                        self._send_error(frame.session, message)
                        self._drop_session(sessions, ctx)
                        failures.append(message)
                        if not sessions:
                            raise TransferError(message)
                        continue
                    self._finish_file(
                        ctx, sessions, bool(frame.seq), saved_files
                    )
                elif frame.ftype == F_CANCEL:
                    self._drop_session(sessions, ctx)
                    if not sessions:
                        raise TransferCancelled("发送方取消了传输")
                elif frame.ftype == F_ERROR:
                    message = _error_text(frame)
                    self._drop_session(sessions, ctx)
                    failures.append(message)
                    if not sessions:
                        raise TransferError(message)
                # 其它帧（旧 ACK、重复帧等）忽略
        except TransferCancelled:
            self._cancel_all(sessions)
            raise
        except BaseException:
            self._fail_all(sessions)
            raise

        total_bytes = sum(os.path.getsize(p) for p in saved_files if os.path.isfile(p))
        message = (
            f"DPUART 接收完成：{len(saved_files)} 个文件，"
            f"{human_size(total_bytes)}"
        )
        if failures:
            message += f"；{len(failures)} 个文件失败"
        self.disconnect_safe = False
        self._notify_pause_ready(False)
        return TransferResult(
            saved_files,
            total_bytes,
            message,
            frame_errors=self.frame_errors,
        )

    # ------------------------------------------------------------------
    # 清理
    # ------------------------------------------------------------------
    def _cancel_all(self, sessions: dict[int, _RxSession]) -> None:
        if self.stream is not None:
            for session in list(sessions):
                try:
                    self._send(session, F_CANCEL)
                except Exception:
                    pass
        for ctx in list(sessions.values()):
            self._cleanup(ctx.file_handle, ctx.tmp_path)
            if ctx.final_path:
                self._reserved_targets.discard(ctx.final_path)
        sessions.clear()
        self.disconnect_safe = False
        self._notify_pause_ready(False)

    def _fail_all(self, sessions: dict[int, _RxSession]) -> None:
        if self.stream is not None:
            for session in list(sessions):
                self._send_error(session, "receiver error")
        for ctx in list(sessions.values()):
            self._cleanup(ctx.file_handle, ctx.tmp_path)
            if ctx.final_path:
                self._reserved_targets.discard(ctx.final_path)
        sessions.clear()
        self.disconnect_safe = False
        self._notify_pause_ready(False)


# 避免在模块顶部导入 encode_frame 时形成过长的 import 列表，同时保持工具函数可见。
from .dpuart import encode_frame as _encode_frame  # noqa: E402


def _encode(ftype: int, session: int = 0, seq: int = 0, value: int = 0,
            payload: bytes = b"") -> bytes:
    return _encode_frame(ftype, session, seq, value, payload)


def _error_text(frame: Frame) -> str:
    return frame.payload.decode("utf-8", errors="replace") or "对端报告错误"


# ---------------------------------------------------------------------------
# 多文件发送调度
# ---------------------------------------------------------------------------
@dataclass
class _DpuartJob:
    key: str
    path: str
    order: int
    total: int
    sender: Optional[DpuartSender] = None
    thread: Optional[threading.Thread] = None
    state: str = "queued"
    transferred: int = 0
    error: str = ""
    result: Optional[TransferResult] = None
    started: bool = False


class DpuartBatchSender(TransferSession):
    """把多个文件分别作为 DPUART 会话排队发送，支持逐文件暂停。

    同一时间只有一个会话真正占用串口。暂停一个会话后，调度器会把下一个
    排队的文件作为新的 DPUART 会话启动；暂停中的会话不读串口，恢复时会
    重新经过 ``RESUME`` 握手。因此不需要把多个会话的数据交错发送，也能实现
    “暂停一个文件后继续发送其他文件”。
    """

    name = "DPUART 发送"
    # 进度窗口里的暂停是“全部暂停”，快速发送列表中还可以逐文件暂停/继续。
    supports_pause = True
    pause_label = "全部暂停"
    resume_label = "全部继续"
    pause_tooltip = (
        "暂停所有未完成的文件；逐文件暂停/继续请在快速发送列表切到 DPUART 后操作。"
        "全部暂停并得到对端确认后可以断开串口，重新连接后点“全部继续”。"
    )

    def __init__(
        self,
        stream: ByteStream,
        paths: Optional[list[str]] = None,
        path: Optional[str] = None,
        packet_size: int = DEFAULT_PACKET_SIZE,
        start_timeout: float = 600.0,
        ack_timeout: float = 5.0,
        names: Optional[dict[str, str]] = None,
    ) -> None:
        super().__init__(stream, None, None)
        self._remote_names: dict[str, str] = {}
        self._update_remote_names_locked(names)
        selected = list(paths) if paths is not None else ([path] if path else [])
        self.packet_size = max(128, min(16384, int(packet_size)))
        self.start_timeout = max(0.5, float(start_timeout))
        self.ack_timeout = max(0.5, float(ack_timeout))
        self._cond = threading.Condition(threading.RLock())
        self._jobs: dict[str, _DpuartJob] = {}
        self._active_key: Optional[str] = None
        self._order = 0
        self._running = False
        self._closing = False
        self.frame_errors = 0
        self._safe_disconnect = False
        #: 任一子会话收到接收方的 F_CANCEL 后置位，整批任务都必须终止。
        self._remote_cancel = threading.Event()
        # 全部会话都暂停时没有子线程读串口，由调度器被动监收 CANCEL；
        # 只在串口仍打开时读取，断开后不依赖串口。
        self._monitor_io = (
            DpuartFrameIO(stream) if stream is not None else None
        )
        self.on_pause_ready = None
        for item in selected:
            self._add_job_locked(item)

    @property
    def disconnect_safe(self) -> bool:
        """所有未结束文件都已确认暂停时，才允许真正断开串口。"""
        return self._safe_disconnect

    @property
    def remote_cancelled(self) -> bool:
        """是否因为接收方取消而结束了整批任务。"""
        return self._remote_cancel.is_set()

    def _notify_pause_ready(self, ready: bool) -> None:
        callback = self.on_pause_ready
        if callback is not None:
            try:
                callback(ready)
            except Exception:
                pass

    def _refresh_disconnect_safe_locked(self) -> None:
        states = [job.state for job in self._jobs.values()]
        # 只有从进度窗口执行“全部暂停”时才提供断线续传语义；逐文件暂停时
        # 用户可能马上要发送其他文件，断开会把链路也断掉。
        safe = (
            self.paused
            and bool(states)
            and any(state == "paused" for state in states)
            and all(
                state in ("paused", "done", "failed", "cancelled")
                for state in states
            )
        )
        if safe == self._safe_disconnect:
            return
        self._safe_disconnect = safe
        self._notify_pause_ready(safe)

    # ------------------------------------------------------------------
    # 队列维护
    # ------------------------------------------------------------------
    def _update_remote_names_locked(
        self, names: Optional[dict[str, str]]
    ) -> None:
        for value_path, value_name in (names or {}).items():
            key = file_key(str(value_path))
            name = str(value_name).strip()
            if name:
                self._remote_names[key] = name
            else:
                self._remote_names.pop(key, None)

    def _add_job_locked(self, path: str) -> bool:
        normalized = os.path.normpath(path)
        if not os.path.isfile(normalized):
            return False
        key = file_key(normalized)
        if key in self._jobs:
            return False
        try:
            total = os.path.getsize(normalized)
        except OSError:
            return False
        sender = DpuartSender(
            self.stream,
            path=normalized,
            packet_size=self.packet_size,
            start_timeout=self.start_timeout,
            ack_timeout=self.ack_timeout,
            names={key: self._remote_names[key]} if key in self._remote_names else None,
        )
        job = _DpuartJob(
            key=key, path=normalized, order=self._order, total=total,
            sender=sender,
            state="paused" if self.paused else "queued",
        )
        self._order += 1
        sender.progress = lambda progress, job=job: self._on_job_progress(
            job, progress
        )
        sender.on_pause_ready = lambda ready, job=job: self._on_pause_ready(
            job, ready
        )
        self._jobs[key] = job
        self._refresh_disconnect_safe_locked()
        return True

    def update_names(self, names: Optional[dict[str, str]]) -> None:
        """用最新别名表替换队列名称；尚未开始的文件会使用新名字。"""
        updated: dict[str, str] = {}
        for value_path, value_name in (names or {}).items():
            key = file_key(str(value_path))
            name = str(value_name).strip()
            if name:
                updated[key] = name
        with self._cond:
            self._remote_names = updated
            for job in self._jobs.values():
                if job.sender is not None:
                    job.sender.set_remote_name(
                        job.path, self._remote_names.get(job.key, "")
                    )
            self._cond.notify_all()

    def enqueue_files(
        self,
        paths: list[str],
        names: Optional[dict[str, str]] = None,
    ) -> int:
        """在传输进行中追加文件；返回实际加入队列的数量。

        ``names`` 用于同时传入新加入文件在接收端使用的文件名（别名）。
        """
        added = 0
        with self._cond:
            if self._closing or self.cancel.is_set():
                return 0
            self._update_remote_names_locked(names)
            for path in paths:
                if self._add_job_locked(path):
                    added += 1
            if added:
                self._cond.notify_all()
        return added

    def pause_file(self, path: str) -> bool:
        """暂停指定文件的会话。未开始的文件会暂时不启动。"""
        key = file_key(path)
        with self._cond:
            job = self._jobs.get(key)
            if job is None:
                return False
            if job.state == "queued":
                job.state = "paused"
                self._refresh_disconnect_safe_locked()
                self._cond.notify_all()
                return True
            if job.state == "active" and job.sender is not None:
                if not job.sender.request_pause():
                    return False
                job.state = "pausing"
                self._cond.notify_all()
                return True
        return False

    def resume_file(self, path: str) -> bool:
        """恢复指定文件；真正占用串口要等调度器轮到它。"""
        key = file_key(path)
        with self._cond:
            job = self._jobs.get(key)
            if job is None or job.state != "paused":
                return False
            job.state = "queued"
            self._refresh_disconnect_safe_locked()
            self._cond.notify_all()
            return True

    def job_states(self) -> dict[str, dict]:
        """供界面读取的快照：路径键 -> 状态/错误/进度。"""
        with self._cond:
            result = {}
            for job in self._jobs.values():
                result[job.key] = {
                    "path": job.path,
                    "state": job.state,
                    "error": job.error,
                    "transferred": job.transferred,
                    "total": job.total,
                    "order": job.order,
                }
            return result

    def active_path(self) -> str:
        with self._cond:
            job = self._jobs.get(self._active_key or "")
            return job.path if job is not None else ""

    # ------------------------------------------------------------------
    # 进程控制
    # ------------------------------------------------------------------
    def request_cancel(self) -> None:
        with self._cond:
            self.cancel.set()
            for job in self._jobs.values():
                if job.sender is not None:
                    job.sender.request_cancel()
            self._cond.notify_all()

    def request_pause(self) -> bool:
        """进度窗口的暂停：暂停所有尚未完成/未暂停的文件。"""
        if not super().request_pause():
            return False
        with self._cond:
            for job in self._jobs.values():
                if job.state == "queued":
                    job.state = "paused"
                elif job.state in ("active", "resuming") and job.sender is not None:
                    if job.state == "active" and job.sender.request_pause():
                        job.state = "pausing"
                    elif job.state == "resuming":
                        # 恢复握手还没结束时又点了暂停：让子会话在恢复后自行停下。
                        job.sender.request_pause()
            self._refresh_disconnect_safe_locked()
            self._cond.notify_all()
        return True

    def request_resume(self) -> None:
        """进度窗口的继续：恢复所有暂停中的文件。"""
        if not self.paused:
            return
        super().request_resume()
        with self._cond:
            for job in self._jobs.values():
                if job.state == "paused":
                    job.state = "queued"
                elif job.state == "pausing" and job.sender is not None:
                    # 暂停握手还没完成就点继续：取消这次暂停请求。
                    job.sender.request_resume()
                    job.state = "resuming"
            self._refresh_disconnect_safe_locked()
            self._cond.notify_all()

    def _on_pause_ready(self, job: _DpuartJob, ready: bool) -> None:
        with self._cond:
            if ready:
                if job.state in ("active", "pausing"):
                    job.state = "paused"
                    if self._active_key == job.key:
                        self._active_key = None
            else:
                if job.state == "resuming":
                    job.state = "active"
            self._refresh_disconnect_safe_locked()
            self._cond.notify_all()

    def _on_job_progress(self, job: _DpuartJob, progress: Progress) -> None:
        with self._cond:
            job.transferred = min(max(0, progress.transferred), job.total)
            self._cond.notify_all()
            jobs = list(self._jobs.values())
            active_key = self._active_key
            active = self._jobs.get(active_key or "")
            total = sum(item.total for item in jobs)
            done = sum(
                item.total if item.state == "done" else item.transferred
                for item in jobs
            )
            paused = sum(1 for item in jobs if item.state == "paused")
            queued = sum(1 for item in jobs if item.state == "queued")
            index = next(
                (i for i, item in enumerate(jobs, start=1)
                 if item.key == job.key),
                1,
            )
        if self.progress is None:
            return
        message = progress.message or "发送中"
        if job.state in ("paused", "pausing"):
            if self.paused:
                message = "已全部暂停（可断开串口，重连后点“全部继续”）"
            else:
                message = "该文件已暂停（在快速发送列表点“继续”恢复）"
        if active is not job:
            suffix = []
            if paused:
                suffix.append(f"已暂停 {paused} 个")
            if queued:
                suffix.append(f"排队 {queued} 个")
            if suffix:
                message = f"{message}（{'，'.join(suffix)}）"
        try:
            self.progress(
                Progress(
                    filename=progress.filename,
                    transferred=done,
                    total=total,
                    index=index,
                    count=max(1, len(jobs)),
                    message=message,
                    bytes_per_second=progress.bytes_per_second,
                    elapsed=progress.elapsed,
                )
            )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 调度线程
    # ------------------------------------------------------------------
    def _needs_cancel_monitor_locked(self) -> bool:
        """当前是否没有任何子线程在读串口，但批次仍未结束。"""
        jobs = list(self._jobs.values())
        if not jobs or all(job.state in _TERMINAL_STATES for job in jobs):
            return False
        return not any(
            job.state in ("active", "pausing", "resuming") for job in jobs
        )

    def _poll_remote_cancel(self) -> None:
        """全部暂停/无人读取时，检查接收端发来的 CANCEL。

        暂停的会话线程按协议不访问串口，因此接收端此时点“取消”发出的
        F_CANCEL 需要由调度器读取。串口已断开时直接跳过，不改变
        “全部暂停后可断口”的行为。
        """
        io = self._monitor_io
        if io is None:
            return
        try:
            is_open = getattr(self.stream, "is_open", True)
            if callable(is_open):
                is_open = is_open()
            if not is_open:
                return
        except Exception:
            return
        try:
            frame = io.read_frame(0.02)
        except DpuartFrameError:
            return
        except Exception:
            return
        if frame is not None and frame.ftype == F_CANCEL:
            self._remote_cancel.set()
            raise TransferCancelled("接收方取消了传输")

    def _schedule(self) -> None:
        with self._cond:
            if self._active_key is not None:
                return
            candidates = sorted(
                (job for job in self._jobs.values()
                 if job.state == "queued"),
                key=lambda item: item.order,
            )
            if not candidates:
                return
            # 旧接收端只认识一个会话；暂停中的会话如果没有多会话能力，
            # 就先不发新会话。等旧会话恢复/结束后再让排队的文件继续。
            legacy_paused = any(
                item.state == "paused"
                and item.thread is not None
                and item.sender is not None
                and item.sender.peer_multi_session is False
                for item in self._jobs.values()
            )
            job = None
            for candidate in candidates:
                if candidate.thread is None and legacy_paused:
                    continue
                job = candidate
                break
            if job is None:
                return
            if job.thread is None:
                job.state = "active"
                job.started = True
                self._active_key = job.key
                thread = threading.Thread(
                    target=self._run_job, args=(job,),
                    name=f"dpuart-send-{job.order}",
                    daemon=True,
                )
                job.thread = thread
                thread.start()
            else:
                job.state = "resuming"
                self._active_key = job.key
                if job.sender is not None:
                    job.sender.request_resume()

    def _run_job(self, job: _DpuartJob) -> None:
        sender = job.sender
        result: Optional[TransferResult] = None
        error = ""
        cancelled = False
        try:
            if sender is None:
                raise TransferError("没有可发送的会话")
            result = sender.run()
        except TransferCancelled:
            cancelled = True
            if sender is not None and getattr(sender, "remote_cancelled", False):
                # 接收端取消一个会话意味着它已经退出接收流程；继续启动队列里
                # 的其他文件只会一直等不到 START_ACK，并让界面一直处于忙碌。
                # 因此这里升级为整批取消，并通知其他（含已暂停的）子会话退出。
                self._remote_cancel.set()
                self.request_cancel()
        except Exception as exc:  # noqa: BLE001 - 显示给用户
            error = str(exc) or exc.__class__.__name__
        with self._cond:
            job.result = result
            job.error = error
            if cancelled:
                job.state = "cancelled"
            elif error:
                job.state = "failed"
            else:
                job.state = "done"
                if result is not None:
                    job.transferred = min(result.bytes_transferred, job.total)
            if sentry := self._jobs.get(job.key):
                if sentry is job and self._active_key == job.key:
                    self._active_key = None
            self._refresh_disconnect_safe_locked()
            self._cond.notify_all()

    def _all_terminal(self) -> bool:
        return all(job.state in _TERMINAL_STATES for job in self._jobs.values())

    def _join_children(self) -> None:
        with self._cond:
            jobs = list(self._jobs.values())
        for job in jobs:
            thread = job.thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=5.0)

    def run(self) -> TransferResult:
        with self._cond:
            if not self._jobs:
                raise TransferError("没有可发送的文件")
            self._running = True
        try:
            while True:
                if self._remote_cancel.is_set():
                    raise TransferCancelled("接收方取消了传输")
                self._check_cancel()
                self._schedule()
                with self._cond:
                    if self._all_terminal():
                        self._closing = True
                        break
                    monitor = self._needs_cancel_monitor_locked()
                    if not monitor:
                        self._cond.wait(0.05)
                if monitor:
                    self._poll_remote_cancel()
            self._join_children()
            # 最后一个子会话也可能在我方读完队列状态后收到 F_CANCEL，
            # 因此结束前再确认一次，避免把远端取消误报为成功。
            if self._remote_cancel.is_set():
                raise TransferCancelled("接收方取消了传输")
            return self._make_result()
        except TransferCancelled:
            self._cancel_children()
            raise
        except BaseException:
            self._cancel_children()
            raise

    def _cancel_children(self) -> None:
        with self._cond:
            for job in self._jobs.values():
                if job.sender is not None:
                    job.sender.request_cancel()
            self._cond.notify_all()
        self._join_children()
        # 从未启动的排队文件没有线程来更新状态，这里统一收尾，防止界面
        # 在整批取消后仍显示“排队中”。
        with self._cond:
            for job in self._jobs.values():
                if job.state not in _TERMINAL_STATES:
                    job.state = "cancelled"
            self._refresh_disconnect_safe_locked()
            self._cond.notify_all()

    def _make_result(self) -> TransferResult:
        with self._cond:
            jobs = list(self._jobs.values())
            self.frame_errors = sum(
                int(getattr(job.sender, "frame_errors", 0) or 0)
                for job in jobs
            )
            completed = [job for job in jobs if job.state == "done"]
            failures = [job for job in jobs if job.state == "failed"]
            cancelled = [job for job in jobs if job.state == "cancelled"]
        if self._remote_cancel.is_set():
            raise TransferCancelled("接收方取消了传输")
        if self.cancel.is_set():
            raise TransferCancelled("传输已取消")
        if not completed and cancelled:
            raise TransferCancelled("传输已取消")
        if not completed and failures:
            raise TransferError(failures[0].error or "DPUART 发送失败")
        total = sum(job.total for job in completed)
        files = [job.path for job in completed]
        message = f"DPUART 发送完成：{len(files)} 个文件，{human_size(total)}"
        if failures:
            message += f"；{len(failures)} 个文件失败"
        if cancelled:
            message += f"；{len(cancelled)} 个文件已取消"
        return TransferResult(
            files, total, message, frame_errors=self.frame_errors
        )
