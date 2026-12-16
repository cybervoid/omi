package xyz.canardoux.TauEngine;

import android.media.AudioRecord;
import android.os.Handler;
import android.util.Log;
import java.util.ArrayList;
import static android.os.Handler.pending;
import static xyz.canardoux.TauEngine.Flauto.t_CODEC.pcm16;

public class RecorderTest {
    private final FlautoRecorderEngine engine = new FlautoRecorderEngine();
    private final FlautoRecorder session = new FlautoRecorder(engine);

    private void start() throws Exception {
        engine._startRecorder(1, true, 16000, 256000, 256, pcm16, null, 1, false, false, session);
        reader(0);
    }

    private Handler.Task reader(long delayMs) {
        assert pending.size() == 1 : "expected one reader, pending=" + pending.size();
        Handler.Task task = pending.element();
        assert task.delayMs() == delayMs : "expected " + delayMs + "ms, got " + task.delayMs() + "ms";
        return task;
    }

    private void read(int result) {
        AudioRecord mic = AudioRecord.current;
        mic.reads = 0;
        mic.result = result;
        pending.remove().callback().run();
        assert mic.reads == 1 : "expected one read";
    }

    private void idle() {
        int before = session.frames.size();
        for (int i = 0; i < 100; i++) {
            read(0);
            reader(10);
        }
        assert session.frames.size() == before : "empty frame";
    }

    private void stream() {
        int before = session.frames.size();
        for (int i = 0; i < 1000; i++) {
            int size = 2 + 2 * (i % 64);
            read(size);
            // PCM may be delivered inline or posted ahead of the next reader.
            if (pending.size() == 2) {
                Handler.Task delivery = pending.remove();
                assert delivery.delayMs() == 0;
                delivery.callback().run();
            }
            reader(0);
            assert session.frames.size() == before + i + 1 : "missing or duplicate frame";
            byte[] frame = session.frames.get(before + i);
            assert frame.length == size;
            for (int j = 0; j < size; j++) assert frame[j] == (byte) (size + j) : "PCM order";
        }
    }

    private void lifecycle() throws Exception {
        read(2); // May leave an undelivered PCM callback as well as a reader.
        int before = session.frames.size();
        boolean paused = engine.pauseRecorder();
        assert paused && !AudioRecord.current.recording && pending.isEmpty() : "pause";
        boolean resumed = engine.resumeRecorder();
        assert resumed && AudioRecord.current.recording;
        engine.resumeRecorder(); // A repeated resume must not fork the reader chain.
        reader(0);
        read(0);
        Runnable stale = reader(10).callback();
        engine._stopRecorder();
        assert AudioRecord.current.released && pending.isEmpty() : "stop";
        start();
        Handler.Task fresh = reader(0);
        stale.run(); // Simulate a callback already dequeued before cancellation.
        assert AudioRecord.current.reads == 0 && reader(0) == fresh : "stale reader after restart";
        assert session.frames.size() == before;
    }

    private void failure() {
        assert Log.errors.isEmpty() && session.stops == 0;
        int before = session.frames.size();
        read(-6);
        assert Log.errors.stream().anyMatch(message -> message.contains("-6")) : "missing read error";
        assert session.stops == 1 && AudioRecord.current.released : "session not stopped";
        assert session.frames.size() == before && pending.isEmpty() : "work after read error";
    }

    public static void main(String[] args) throws Exception {
        RecorderTest test = new RecorderTest();
        test.start();
        test.idle();
        test.stream();
        test.lifecycle();
        test.stream();
        test.failure();
        System.out.println("PASS: PCM16 idle, ordered bounded reads, pause/resume, restart, read error");
    }
}

// Minimal TauEngine collaborators for the PCM16 streaming path.
class FlautoRecorder {
    private final FlautoRecorderEngine engine;
    final ArrayList<byte[]> frames = new ArrayList<>();
    int stops;

    FlautoRecorder(FlautoRecorderEngine engine) { this.engine = engine; }
    void recordingData(byte[] bytes) { frames.add(bytes); }
    void recordingDataInt16(ArrayList<byte[]> channels) { throw new AssertionError(); }
    void recordingDataFloat32(ArrayList<float[]> channels) { throw new AssertionError(); }

    void stopRecorder() { throw new AssertionError("unsolicited Dart stop completion"); }

    void stop() {
        stops++;
        try {
            engine._stopRecorder();
        } catch (Exception e) {
            throw new AssertionError(e);
        }
    }
}

class Flauto {
    enum t_CODEC { defaultCodec, aacADTS, opusOGG, opusCAF, mp3, vorbisOGG, pcm16, pcm16WAV,
                   pcm16AIFF, pcm16CAF, flac, aacMP4, amrNB, amrWB, pcm8, pcmFloat32 }
}

interface FlautoRecorderInterface {}

class FlautoWaveHeader {
    static final int FORMAT_PCM = 1, HEADER_LENGTH = 44;
    FlautoWaveHeader(int format, short channels, int rate, short bits, int size) {}
    void write(java.io.OutputStream output) { throw new AssertionError(); }
}
