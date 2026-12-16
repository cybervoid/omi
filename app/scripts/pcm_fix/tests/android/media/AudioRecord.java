package android.media;

public class AudioRecord {
    public static final int STATE_INITIALIZED = 1, READ_NON_BLOCKING = 1;
    public static AudioRecord current;
    public int reads, result;
    public boolean recording, released;

    public AudioRecord(int source, int rate, int channels, int format, int size) {
        current = this;
    }

    public static int getMinBufferSize(int rate, int channels, int format) { return 64; }
    public int getState() { return STATE_INITIALIZED; }
    public int getAudioSessionId() { return 1; }
    public void startRecording() { recording = true; }
    public void stop() { recording = false; }
    public void release() { released = true; }

    public int read(byte[] buffer, int offset, int size, int mode) {
        assert recording && !released : "read while paused or released";
        assert mode == READ_NON_BLOCKING;
        reads++;
        assert reads == 1 : "multiple reads in one turn";
        for (int i = 0; i < result; i++) buffer[offset + i] = (byte) (result + i);
        return result;
    }

    public int read(float[] buffer, int offset, int size, int mode) {
        throw new AssertionError("expected PCM16");
    }
}
