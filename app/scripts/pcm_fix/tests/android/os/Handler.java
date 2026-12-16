package android.os;

import java.util.ArrayDeque;

// A test explicitly advances one main-loop callback at a time. The only
// delayed work expected is a solitary reader after a zero-byte read.
public class Handler {
    public record Task(Handler owner, Runnable callback, long delayMs) {}
    public static final ArrayDeque<Task> pending = new ArrayDeque<>();

    public Handler(Looper looper) {}

    public boolean post(Runnable callback) {
        return postDelayed(callback, 0);
    }

    public boolean postDelayed(Runnable callback, long delayMs) {
        return pending.add(new Task(this, callback, delayMs));
    }

    public void removeCallbacksAndMessages(Object token) {
        assert token == null;
        pending.removeIf(task -> task.owner() == this);
    }
}
