"""隐藏 Tk 的结构断言；不把请求几何冒充为已渲染像素。

最终控件边界、裁切与文字可读性由正式前端的 Edge 无头验收承担；
此处只验证兼容 Tk 的真实管理器、配置、字体请求与状态。
"""

import tkinter.font as tkfont


def assert_hidden_structure(case, app) -> None:
    root = app.root
    root.update_idletasks()
    case.assertEqual(root.state(), "withdrawn")
    case.assertFalse(root.winfo_ismapped())
    controls = (
        app.output_entry, app.pick_output_button, app.same_check, app.date_entry,
        app.execute_button, app.batch_entry, app.undo_button, app.copy_button,
        app.export_button, app.open_button, app.canvas, app.template,
        app.summary, app.template_hint, app.batch_h_button, app.invert_button,
        *app.material_buttons.values(),
    )
    if app.material.get() == "P":
        controls += tuple(app.image_buttons.values())
        case.assertEqual(app.image_options.winfo_manager(), "pack")
    else:
        case.assertEqual(app.image_options.winfo_manager(), "")
    for widget in controls:
        with case.subTest(control=str(widget)):
            # 检查整条父链仍被布局管理，而不是仅检查子控件自身。
            parent = widget
            while parent is not root:
                case.assertTrue(parent.winfo_manager(), str(parent))
                parent = parent.master
            case.assertGreater(widget.winfo_reqwidth(), 0)
            case.assertGreater(widget.winfo_reqheight(), 0)
            if widget.winfo_class() in ("Button", "Checkbutton"):
                measured = tkfont.Font(root=root, font=widget.cget("font")).measure(widget.cget("text"))
                case.assertGreater(measured, 0)
                # 不把 Tk 的请求宽度当作最终文本容纳宽度；这里只验证未强制字符宽度。
                case.assertEqual(int(widget.cget("width")), 0)
    case.assertEqual(app.output_entry.pack_info()["fill"], "x")
    case.assertEqual(app.pick_output_button.pack_info()["side"], "right")
    case.assertEqual(app.output_modes.winfo_manager(), "" if app.same.get() else "pack")
    case.assertEqual(int(app.rail.cget("width")), app.p(304))
    minimum_width, minimum_height = root.minsize()
    case.assertGreaterEqual(minimum_width, app.p(1160))
    case.assertGreater(minimum_height, 0)
    case.assertEqual(app.runtime_errors, [])
