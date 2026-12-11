// Content-free, process-local flight recorder, like RingCustodyDiagnostics.
// Release stdout uses Android's bounded logcat buffer, not files or telemetry.
import 'dart:collection';
import 'dart:convert';

enum PhoneCaptureEvent {
  requested,
  foregroundRequested,
  inputOpening,
  inputStarted,
  started,
  lifecycle,
  pulse,
  stopQueued,
  stopRequested,
  drained,
  custodyConfirmed,
  custodyUnconfirmed,
  startFailed,
  admissionRejected,
  consumerError,
  walRejected,
  streamError,
  streamDone,
  audioInterruption,
  foregroundStarting,
  foregroundStarted,
  foregroundFailed,
  foregroundStopping,
  foregroundStopped,
  foregroundDestroyed,
}

class PhoneCaptureDiagnostics {
  PhoneCaptureDiagnostics({int Function()? ticks, void Function(String)? output})
      : _ticks = ticks ?? (() => _watch.elapsedMilliseconds),
        _output = output ?? _releaseOutput;
  static final _watch = Stopwatch()..start();
  static final shared = PhoneCaptureDiagnostics();
  static const maxRows = 96;
  static const maxSessionEvents = 128;
  final int Function() _ticks;
  final void Function(String) _output;
  final _rows = Queue<Map<String, Object>>();
  int _start = 0;
  int _lastPulse = 0;
  int _events = 0;
  int _frames = 0;
  int _bytes = 0;
  int _pcmReceived = 0;
  int _pcmAdmitted = 0;
  int _walFrames = 0;
  int _batchFrames = 0;
  int _lastFrame = 0;
  bool active = false;
  bool _terminalRecorded = false;

  static void _releaseOutput(String line) {
    // Unlike debug-only Talker output, stdout remains available in release.
    // ignore: avoid_print
    print(line);
  }

  void begin() {
    _start = _lastPulse = _lastFrame = _ticks();
    _events = _frames = _bytes = _walFrames = _batchFrames = _pcmReceived = _pcmAdmitted = 0;
    active = true;
    _terminalRecorded = false;
    event(PhoneCaptureEvent.requested);
  }

  void pcm(int bytes, {bool admitted = false}) {
    if (!active || bytes <= 0) return;
    if (admitted) {
      _pcmAdmitted += bytes;
    } else {
      _pcmReceived += bytes;
    }
  }

  void frame(int bytes) {
    if (!active || bytes <= 0) return;
    _frames++;
    _bytes += bytes;
    _lastFrame = _ticks();
  }

  // WAL acceptance is not a durable flush; batch acceptance is separate too.
  void custody({required bool wal, required int frames}) {
    if (!active || frames <= 0) return;
    if (wal) {
      _walFrames += frames;
    } else {
      _batchFrames += frames;
    }
  }

  void pulse() {
    if (!active || _ticks() - _lastPulse < 30000) return;
    _lastPulse = _ticks();
    event(PhoneCaptureEvent.pulse);
  }

  void event(PhoneCaptureEvent event, {String reason = 'none', String phase = 'none'}) {
    // No caller text (including exception messages or identifiers) is emitted.
    const reasons = {
      'none',
      'unknown',
      'user_stopped',
      'user_discarded',
      'interrupted',
      'capture_interrupted',
      'operator_disabled',
      'call',
      'account_changed',
      'start_interrupted',
      'ownership_lost',
      'feature_disabled',
      'no_frames',
      'timeout',
      'normal'
    };
    const phases = {'none', 'unknown', 'resumed', 'inactive', 'hidden', 'paused', 'detached', 'start', 'stop'};
    final terminal = event == PhoneCaptureEvent.custodyConfirmed || event == PhoneCaptureEvent.custodyUnconfirmed;
    if (terminal) {
      if (_terminalRecorded) return;
      _terminalRecorded = true;
    } else if (_events++ >= maxSessionEvents) {
      return;
    }
    final now = _ticks();
    final row = <String, Object>{
      'event': event.name,
      'reason': reasons.contains(reason) ? reason : 'unknown',
      'phase': phases.contains(phase) ? phase : 'unknown',
      'active': active,
      'elapsed_ms': active ? (now - _start).clamp(0, 2147483647) : 0,
      'frames': _frames,
      'encoded_bytes': _bytes,
      'pcm_received_bytes': _pcmReceived,
      'pcm_admitted_bytes': _pcmAdmitted,
      'wal_accepted_frames': _walFrames,
      'batch_accepted_frames': _batchFrames,
      'last_frame_age_ms': active ? (now - _lastFrame).clamp(0, 2147483647) : 0,
    };
    _rows.add(row);
    while (_rows.length > maxRows) {
      _rows.removeFirst();
    }
    try {
      _output('[PhoneCaptureDiag] ${jsonEncode(row)}');
    } catch (_) {
      // Observation must not change capture behavior.
    }
  }

  void end() {
    active = false;
  }

  List<Map<String, Object>> snapshot() => _rows.map((row) => Map<String, Object>.of(row)).toList();
}
