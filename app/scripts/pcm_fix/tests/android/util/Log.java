package android.util;

import java.util.ArrayList;

public class Log {
    public static final ArrayList<String> errors = new ArrayList<>();

    public static int e(String tag, String message) {
        errors.add(message);
        return 0;
    }

    public static int e(String tag, String message, Throwable cause) {
        return e(tag, message + ": " + cause);
    }
}
