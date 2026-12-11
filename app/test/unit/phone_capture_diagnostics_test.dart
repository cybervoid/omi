import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:omi/services/capture/phone_capture_diagnostics.dart';

void main() {
  late int ticks;
  late List<String> output;
  late PhoneCaptureDiagnostics diagnostics;
  setUp(() {
    ticks = 0;
    output = [];
    diagnostics = PhoneCaptureDiagnostics(ticks: () => ticks, output: output.add);
  });

  test('fake foreground, lock, app switch and normal stop preserve counters', () {
    diagnostics.begin();
    diagnostics.event(PhoneCaptureEvent.foregroundStarted);
    diagnostics.event(PhoneCaptureEvent.started);
    for (var second = 0; second < 600; second++) {
      ticks += 1000;
      diagnostics.pcm(32000);
      diagnostics.pcm(32000, admitted: true);
      for (var frame = 0; frame < 100; frame++) {
        diagnostics.frame(20);
        diagnostics.custody(wal: true, frames: 1);
      }
      if (second == 30) diagnostics.event(PhoneCaptureEvent.lifecycle, phase: 'paused');
      if (second == 400) diagnostics.event(PhoneCaptureEvent.lifecycle, phase: 'resumed');
      diagnostics.pulse();
    }
    diagnostics.event(PhoneCaptureEvent.stopRequested, reason: 'user_stopped', phase: 'stop');
    diagnostics.event(PhoneCaptureEvent.drained, phase: 'stop');
    diagnostics.event(PhoneCaptureEvent.custodyConfirmed, phase: 'stop');
    diagnostics.end();
    final row = diagnostics.snapshot().last;
    expect(row['elapsed_ms'], 600000);
    expect(row['frames'], 60000);
    expect(row['encoded_bytes'], 1200000);
    expect(row['pcm_admitted_bytes'], 19200000);
    expect(row['wal_accepted_frames'], 60000);
    expect(row['batch_accepted_frames'], 0);
    expect(diagnostics.active, false);
    expect(output.where((s) => s.contains('"event":"pulse"')).length, 20);
    expect(output.length, lessThan(32));
  });

  test('no-frame watchdog evidence differs from audio focus interruption', () {
    diagnostics.begin();
    diagnostics.frame(42);
    ticks = 6000;
    diagnostics.event(PhoneCaptureEvent.stopQueued, reason: 'no_frames');
    expect(diagnostics.snapshot().last['last_frame_age_ms'], 6000);
    diagnostics.event(PhoneCaptureEvent.audioInterruption);
    diagnostics.event(PhoneCaptureEvent.stopRequested, reason: 'interrupted');
    diagnostics.event(PhoneCaptureEvent.custodyUnconfirmed, phase: 'stop');
    expect(diagnostics.snapshot().last['event'], 'custodyUnconfirmed');
    expect(diagnostics.snapshot().map((r) => r['event']), contains('audioInterruption'));
  });

  test('only closed vocabulary and numeric counters reach release stdout', () {
    diagnostics.begin();
    diagnostics.event(PhoneCaptureEvent.stopRequested, reason: 'secret-token/private/transcript', phase: 'account-id');
    final row = jsonDecode(output.last.substring('[PhoneCaptureDiag] '.length));
    expect(row['reason'], 'unknown');
    expect(row['phase'], 'unknown');
    expect(output.join(), isNot(contains('secret-token')));
    expect(output.join(), isNot(contains('account-id')));
    expect(
        row.keys,
        unorderedEquals([
          'event',
          'reason',
          'phase',
          'active',
          'elapsed_ms',
          'frames',
          'encoded_bytes',
          'pcm_received_bytes',
          'pcm_admitted_bytes',
          'wal_accepted_frames',
          'batch_accepted_frames',
          'last_frame_age_ms'
        ]));
  });

  test('bounded ring, output budget, terminal custody retained and fresh start resets', () {
    diagnostics.begin();
    for (var i = 0; i < 10000; i++) {
      diagnostics.event(PhoneCaptureEvent.consumerError);
    }
    expect(diagnostics.snapshot().length, PhoneCaptureDiagnostics.maxRows);
    expect(output.length, PhoneCaptureDiagnostics.maxSessionEvents);
    diagnostics.event(PhoneCaptureEvent.custodyUnconfirmed);
    for (var i = 0; i < 1000; i++) {
      diagnostics.event(PhoneCaptureEvent.custodyUnconfirmed);
    }
    expect(output.length, PhoneCaptureDiagnostics.maxSessionEvents + 1);
    expect(diagnostics.snapshot().last['event'], 'custodyUnconfirmed');
    diagnostics.end();
    diagnostics.begin();
    expect(diagnostics.snapshot().last['frames'], 0);
    expect(diagnostics.snapshot().last['elapsed_ms'], 0);
    final copy = diagnostics.snapshot();
    copy.last['frames'] = 500;
    expect(diagnostics.snapshot().last['frames'], 0);
  });

  test('batch acceptance is not reported as WAL flush proof; observer failure is inert', () {
    diagnostics.begin();
    diagnostics.custody(wal: false, frames: 2);
    diagnostics.event(PhoneCaptureEvent.pulse);
    expect(diagnostics.snapshot().last['wal_accepted_frames'], 0);
    expect(diagnostics.snapshot().last['batch_accepted_frames'], 2);
    final failing = PhoneCaptureDiagnostics(output: (_) => throw StateError('sink'));
    expect(failing.begin, returnsNormally);
    expect(() => failing.event(PhoneCaptureEvent.startFailed), returnsNormally);
  });
}
