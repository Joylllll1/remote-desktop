"""Present full-resolution RGB frames in a Core Animation layer on Tk's main thread."""

import _tkinter

import AppKit
import Quartz as Q
import objc


class MacDisplay:
    def __init__(self, root):
        # A viewer owns a dedicated process. Ignore Tk popups and system helper windows.
        views = [w.contentView() for w in AppKit.NSApp.windows()
                 if w.title() == root.title() and w.isVisible() and w.contentView() is not None]
        if len(views) != 1 or views[0].layer() is None:
            raise RuntimeError("无法定位查看器的原生窗口")
        self.parent = views[0].layer()
        self.layer = Q.CALayer.layer()
        self.color = Q.CGColorSpaceCreateWithName(Q.kCGColorSpaceSRGB)
        self.parent.addSublayer_(self.layer)
        # In macOS Tk 9 the default 20 ms sleep in Python's event loop can
        # exceed an entire frame. Scope the process-wide change to this viewer.
        self.previous_interval = _tkinter.getbusywaitinterval()
        if self.previous_interval > 1:
            _tkinter.setbusywaitinterval(1)

    def present(self, frame, rect):
        x, y, width, height = rect
        if not self.parent.isGeometryFlipped():
            y = self.parent.bounds().size.height - y - height
        with objc.autorelease_pool():
            # The provider owns its bytes beyond the lifetime of the Pillow image.
            provider = Q.CGDataProviderCreateWithCFData(frame.tobytes('raw', 'RGBX'))
            image = Q.CGImageCreate(frame.width, frame.height, 8, 32, 4 * frame.width,
                                    self.color, Q.kCGImageAlphaNoneSkipLast, provider,
                                    None, True, Q.kCGRenderingIntentDefault)
            if image is None:
                raise RuntimeError("无法创建原生桌面图像")
            Q.CATransaction.begin()
            try:
                Q.CATransaction.setDisableActions_(True)
                self.layer.setFrame_(((x, y), (width, height)))
                self.layer.setContents_(image)
                self.layer.setHidden_(False)
            finally:
                Q.CATransaction.commit()

    def hide(self):
        self.layer.setHidden_(True)

    def close(self):
        _tkinter.setbusywaitinterval(self.previous_interval)
        self.layer.removeFromSuperlayer()
        self.layer.setContents_(None)
