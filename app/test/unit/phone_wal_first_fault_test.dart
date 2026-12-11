import 'dart:convert';
import 'dart:io';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:omi/services/wals/live_wal_receipt.dart';
import 'package:omi/services/wals/phone_wal_first_fault.dart';

void main() {
  late List<String> lines;
  late PhoneWalFirstFault diag;
  Map<String, dynamic> row(int i) => jsonDecode(lines[i].substring('[PhoneWalDiag] '.length));
  LiveWalDirectorySyncException directory(Object cause, {bool backoff = false}) =>
      LiveWalDirectorySyncException(cause, circuitOpened: false, reportFailure: !backoff);
  void refuse() => diag.refusal(
      stopIngressClosed: false, storageBlocked: true, retentionReason: 'disk_reserve', bufferedCount: 2000);
  setUp(() {
    lines = [];
    diag = PhoneWalFirstFault(sink: lines.add);
  });

  test('first platform cause survives secondary circuit and refusals; hard budget three', () {
    diag.failure(PhoneWalStage.receiptPrepare,
        error: directory(PlatformException(code: 'invalid_path', message: 'SECRET/path', details: 'owner')));
    for (var i = 0; i < 100; i++) {
      diag.failure(PhoneWalStage.receiptlessWrite, error: directory(StateError('SECRET'), backoff: true));
      diag.failure(PhoneWalStage.phoneDrain, error: const FileSystemException('SECRET', '/path'));
      refuse();
    }
    expect(lines.length, 3);
    expect(row(0)['platform_code'], 'invalid_path');
    expect(row(1)['event'], 'first_backoff');
    expect(row(1)['first_stage'], 'receiptPrepare');
    expect(row(1)['circuit_backoff'], true);
    expect(row(2)['buffered_count'], 2000);
    expect(lines.join(), isNot(contains('SECRET')));
    expect(lines.join(), isNot(contains('/path')));
    expect(lines.join(), isNot(contains('owner')));
  });

  test('native codes, missing plugin, filesystem errno and unknown codes distinguished', () {
    final errors = <Object>[
      directory(PlatformException(code: 'directory_sync_failed', message: 'SECRET')),
      MissingPluginException('SECRET'),
      const FileSystemException('SECRET', '/SECRET', OSError('SECRET', 28)),
      PlatformException(code: 'SECRET', details: {'path': 'SECRET'}),
    ];
    for (final error in errors) {
      diag.reset();
      diag.failure(PhoneWalStage.audioWrite, error: error);
    }
    expect(row(0)['platform_code'], 'directory_sync_failed');
    expect(row(1)['error_class'], 'missing_plugin');
    expect(row(2)['error_class'], 'filesystem');
    expect(row(2)['os_errno'], 28);
    expect(row(3)['platform_code'], 'other');
    expect(lines.join(), isNot(contains('SECRET')));
  });

  test('publication wrapper preserves original instead of cleanup cause', () {
    diag.failure(PhoneWalStage.receiptPrepare,
        error: LiveWalReceiptPublicationException(
            PlatformException(code: 'invalid_path'), directory(StateError('cleanup'), backoff: true)));
    expect(row(0)['publication_failure'], true);
    expect(row(0)['platform_code'], 'invalid_path');
    expect(row(0)['circuit_backoff'], false);
  });

  test('admission reports only supplied counts and allowlisted reason', () {
    diag.failure(PhoneWalStage.admission,
        retentionReason: 'disk_reserve', freeBytes: 100, reservedBytes: 20, proposedBytes: 30);
    expect(row(0)['error_class'], 'no_exception');
    expect(row(0)['free_bytes'], 100);
    expect(row(0)['reserved_bytes'], 20);
    expect(row(0)['proposed_bytes'], 30);
    expect(row(0)['retention_reason'], 'disk_reserve');
    diag.reset();
    diag.refusal(stopIngressClosed: true, storageBlocked: false, retentionReason: 'SECRET', bufferedCount: 0);
    expect(row(1)['first_stage'], 'none');
    expect(row(1)['stop_ingress_closed'], true);
    expect(row(1)['retention_reason'], 'other');
  });

  test('reset re-arms first observations; arbitrary errors and sinks cannot escape', () {
    diag.failure(PhoneWalStage.phoneDrain, error: _Unprintable());
    refuse();
    diag.reset();
    diag.failure(PhoneWalStage.indexSave);
    refuse();
    expect(lines.length, 4);
    expect(row(0)['error_class'], 'other');
    expect(row(2)['stage'], 'indexSave');
    final broken = PhoneWalFirstFault(sink: (_) => throw StateError('sink'));
    expect(() => broken.failure(PhoneWalStage.audioWrite, error: _Unprintable()), returnsNormally);
    expect(
        () => broken.refusal(stopIngressClosed: true, storageBlocked: false, retentionReason: null, bufferedCount: 0),
        returnsNormally);
  });
}

class _Unprintable {
  @override
  String toString() => throw StateError('must not stringify');
}
