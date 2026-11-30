// What's on the phone's screen, as `uiautomator dump` writes it, without that command's
// wait for the screen to hold still: a screen that keeps moving (something playing, a
// timer, a progress bar) never does, and the command gives up ("could not get idle
// state"). agentd pushes uidump.jar to /data/local/tmp and runs it as the shell user:
//
//   CLASSPATH=/system/framework/uiautomator.jar:/data/local/tmp/<jar> app_process /system/bin UiDump
//
// Build (./build.sh): javac against the SDK's android.jar, then d8 into uidump.jar.
import android.accessibilityservice.AccessibilityServiceInfo;
import android.app.UiAutomation;
import android.graphics.Point;
import android.graphics.Rect;
import android.view.Display;
import android.view.accessibility.AccessibilityNodeInfo;

public final class UiDump {
    public static void main(String[] args) throws Exception {
        // The platform's own way in (what `uiautomator dump` uses), so it fits the phone's Android.
        Class<?> shell = Class.forName("com.android.uiautomator.core.UiAutomationShellWrapper");
        Object wrapper = shell.getConstructor().newInstance();
        shell.getMethod("connect").invoke(wrapper);
        int code = 1;
        try {
            UiAutomation ua = (UiAutomation) shell.getMethod("getUiAutomation").invoke(wrapper);
            AccessibilityServiceInfo info = ua.getServiceInfo();
            info.flags |= AccessibilityServiceInfo.FLAG_INCLUDE_NOT_IMPORTANT_VIEWS;
            ua.setServiceInfo(info);
            AccessibilityNodeInfo root = null;
            for (int i = 0; i < 30 && root == null; i++) {
                root = ua.getRootInActiveWindow();
                if (root == null) Thread.sleep(100);
            }
            if (root == null) {
                System.err.println("ERROR: no active window");
            } else {
                Rect screen = new Rect();
                int rotation = 0;
                try {  // the screen as `uiautomator dump` measures it: what's past it is cut off
                    Class<?> displays = Class.forName("android.hardware.display.DisplayManagerGlobal");
                    Display display = (Display) displays.getMethod("getRealDisplay", int.class)
                            .invoke(displays.getMethod("getInstance").invoke(null), Display.DEFAULT_DISPLAY);
                    Point size = new Point();
                    display.getSize(size);
                    screen.set(0, 0, size.x, size.y);
                    rotation = display.getRotation();
                } catch (Throwable e) {
                    root.getBoundsInScreen(screen);
                }
                StringBuilder sb = new StringBuilder("<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>");
                sb.append("<hierarchy rotation=\"").append(rotation).append("\">");
                node(sb, root, 0, screen, 0);
                sb.append("</hierarchy>");
                System.out.println(sb);
                code = 0;
            }
        } finally {
            try { shell.getMethod("disconnect").invoke(wrapper); } catch (Throwable ignored) { }
        }
        System.out.flush();
        System.exit(code);
    }

    private static void node(StringBuilder sb, AccessibilityNodeInfo n, int index, Rect screen, int depth) {
        Rect b = new Rect();
        n.getBoundsInScreen(b);
        b.intersect(screen);
        sb.append("<node");
        attr(sb, "index", Integer.toString(index));
        attr(sb, "text", n.getText());
        attr(sb, "resource-id", n.getViewIdResourceName());
        attr(sb, "class", n.getClassName());
        attr(sb, "package", n.getPackageName());
        attr(sb, "content-desc", n.getContentDescription());
        attr(sb, "checkable", Boolean.toString(n.isCheckable()));
        attr(sb, "checked", Boolean.toString(n.isChecked()));
        attr(sb, "clickable", Boolean.toString(n.isClickable()));
        attr(sb, "enabled", Boolean.toString(n.isEnabled()));
        attr(sb, "focusable", Boolean.toString(n.isFocusable()));
        attr(sb, "focused", Boolean.toString(n.isFocused()));
        attr(sb, "scrollable", Boolean.toString(n.isScrollable()));
        attr(sb, "long-clickable", Boolean.toString(n.isLongClickable()));
        attr(sb, "password", Boolean.toString(n.isPassword()));
        attr(sb, "selected", Boolean.toString(n.isSelected()));
        attr(sb, "bounds", "[" + b.left + "," + b.top + "][" + b.right + "," + b.bottom + "]");
        sb.append(">");
        int count = depth < 200 ? n.getChildCount() : 0;
        for (int i = 0; i < count; i++) {
            AccessibilityNodeInfo child = n.getChild(i);
            if (child != null && child.isVisibleToUser()) node(sb, child, i, screen, depth + 1);
        }
        sb.append("</node>");
    }

    private static void attr(StringBuilder sb, String name, CharSequence value) {
        sb.append(' ').append(name).append("=\"");
        for (int i = 0, n = value == null ? 0 : value.length(); i < n; i++) {
            char c = value.charAt(i);
            switch (c) {
                case '&': sb.append("&amp;"); break;
                case '<': sb.append("&lt;"); break;
                case '>': sb.append("&gt;"); break;
                case '"': sb.append("&quot;"); break;
                case '\n': sb.append("&#10;"); break;
                case '\r': sb.append("&#13;"); break;
                case '\t': sb.append("&#9;"); break;
                default:
                    // what XML can't hold (control characters, half a surrogate pair) becomes a dot
                    if (c < 0x20 || c == 0xFFFE || c == 0xFFFF) sb.append('.');
                    else if (Character.isHighSurrogate(c)) {
                        if (i + 1 < n && Character.isLowSurrogate(value.charAt(i + 1))) sb.append(c).append(value.charAt(++i));
                        else sb.append('.');
                    } else if (Character.isLowSurrogate(c)) sb.append('.');
                    else sb.append(c);
            }
        }
        sb.append('"');
    }
}
