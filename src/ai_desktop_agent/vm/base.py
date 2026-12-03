"""接続先バックエンドの抽象インターフェース。

すべてのVM表示バックエンド（VNC, RDP, 直接X11など）は
このインターフェースを実装する。
"""

import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager

from ai_desktop_agent.vm.screenshot import Screenshot

logger = logging.getLogger(__name__)


def validate_click_position(x: int | None, y: int | None) -> None:
    if (x is None) != (y is None):
        raise ValueError("クリック座標のxとyは両方指定してください")


@contextmanager
def held_input[T](
    down: Callable[[T], object], up: Callable[[T], object], value: T
) -> Iterator[None]:
    """Release even if input reached the guest but its acknowledgement was lost."""
    try:
        down(value)
        yield
    except BaseException:
        try:
            up(value)
        except Exception:
            logger.warning("入力中断後のキー・ボタン解放に失敗", exc_info=True)
        raise
    else:
        up(value)


class DisplayBackend(ABC):
    """VMの画面表示と操作を受け持つバックエンド。

    エージェントはこのインターフェースを通じてVMとやり取りする。
    具体的な通信プロトコル（VNC等）はサブクラスに隠蔽される。
    """

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """接続中かどうか。"""
        ...

    @abstractmethod
    def connect(self, host: str, port: int = 5900, password: str | None = None) -> None:
        """VMに接続する。

        Args:
            host: VNCサーバーのホスト名またはIP。
            port: VNCポート番号。
            password: VNCパスワード（必要なら）。
        """
        ...

    @abstractmethod
    def disconnect(self) -> None:
        """VMから切断する。"""
        ...

    @abstractmethod
    def capture_screen(self) -> Screenshot:
        """画面全体のスクリーンショットを取得する。"""
        ...

    def capture_raw(self) -> Screenshot:
        """オーバーレイなしの生スクリーンショットを取得する。

        デフォルト実装は capture_screen() を呼ぶ。
        オーバーレイ対応のサブクラスはオーバーライドすること。
        """
        return self.capture_screen()

    @abstractmethod
    def capture_region(self, x: int, y: int, width: int, height: int) -> Screenshot:
        """指定領域のスクリーンショットを取得する。"""
        ...

    # ── マウス操作 ──────────────────────────────

    @abstractmethod
    def mouse_move(self, x: int, y: int) -> None:
        """カーソルを (x, y) に移動。"""
        ...

    @abstractmethod
    def mouse_down(self, button: int = 1) -> None:
        """マウスボタンを押下 (1=左, 2=中, 3=右)。"""
        ...

    @abstractmethod
    def mouse_up(self, button: int = 1) -> None:
        """マウスボタンを解放。"""
        ...

    @abstractmethod
    def mouse_scroll(self, direction: str, amount: int) -> None:
        """スクロール。

        Args:
            direction: 'up' または 'down'。
            amount: スクロール量（クリック数）。
        """
        ...

    def mouse_click(self, x: int | None = None, y: int | None = None, button: int = 1) -> None:
        """指定座標をクリック（デフォルト実装: move → down → up）。"""
        validate_click_position(x, y)
        if x is not None and y is not None:
            self.mouse_move(x, y)
        with held_input(self.mouse_down, self.mouse_up, button):
            pass

    def mouse_double_click(
        self, x: int | None = None, y: int | None = None, button: int = 1
    ) -> None:
        """ダブルクリック（デフォルト実装: click → click）。"""
        self.mouse_click(x, y, button)
        self.mouse_click(button=button)

    def mouse_drag(
        self, start_x: int, start_y: int, end_x: int, end_y: int, button: int = 1
    ) -> None:
        """ドラッグ操作（デフォルト実装: move → down → move → up）。"""
        self.mouse_move(start_x, start_y)
        with held_input(self.mouse_down, self.mouse_up, button):
            self.mouse_move(end_x, end_y)

    # ── キーボード操作 ──────────────────────────

    @abstractmethod
    def key_press(self, key: str) -> None:
        """キーを押して離す。"""
        ...

    @abstractmethod
    def key_down(self, key: str) -> None:
        """キーを押し続ける。"""
        ...

    @abstractmethod
    def key_up(self, key: str) -> None:
        """キーを離す。"""
        ...

    @abstractmethod
    def type_text(self, text: str) -> None:
        """テキストを入力する（ペースト使用）。"""
        ...

    def paste_text(self, text: str) -> None:
        """Insert literal text, including tabs and newlines, into the current editor."""
        self.type_text(text)

    def key_combo(self, keys: list[str]) -> None:
        """キーコンビネーション（デフォルト実装: 全部down → 逆順up）。"""
        with ExitStack() as held:
            for key in keys:
                held.enter_context(held_input(self.key_down, self.key_up, key))
