// Owns bounded, content-free first-fault metadata for phone WAL admission.
// Observation never weakens custody or publishes exception text or paths.
import 'dart:convert';
import 'dart:io';

import 'package:flutter/services.dart';

import 'live_wal_receipt.dart';

enum PhoneWalStage {
  filePath,
  admission,
  writeSetup,
  fileCreate,
  receiptPrepare,
  receiptlessBarrier,
  receiptlessWrite,
  audioWrite,
  indexSave,
  phoneDrain,
  stopDrain,
  finishDrain,
}

/// Release stdout only. No identifiers, paths, messages, details, telemetry or I/O.
/// At most three records per explicit start/codec ingress lifecycle: the first
/// fault, first observed directory backoff, and first refusal. Backoff can never
/// replace the first cause. Classification cannot establish native syscall proof.
class PhoneWalFirstFault {
  PhoneWalFirstFault({void Function(String)? sink}) : _sink = sink ?? _stdout;
  final void Function(String) _sink;
  PhoneWalStage? _firstStage;
  bool _refused = false;
  bool _backoff = false;

  static void _stdout(String line) {
    // Intentionally not debugPrint/Logger.debug: required in release builds.
    // ignore: avoid_print
    print(line);
  }

  void reset() {
    _firstStage = null;
    _refused = false;
    _backoff = false;
  }

  static String _reason(String? reason) => switch (reason) {
        null => 'none',
        'disk_reserve' || 'disk_space_unknown' || 'count_cap' => reason,
        _ => 'other',
      };

  void failure(PhoneWalStage stage,
      {Object? error, String? retentionReason, int? freeBytes, int? reservedBytes, int? proposedBytes}) {
    // Nothing from error.toString/runtimeType/message/details/path is serialized.
    var cause = error;
    var directoryFailure = false;
    var circuitOpened = false;
    var circuitBackoff = false;
    var publicationFailure = false;
    for (var depth = 0; depth < 4; depth++) {
      if (cause is LiveWalReceiptPublicationException) {
        publicationFailure = true;
        // Publication's cause is original; directorySyncFailure may be cleanup.
        cause = cause.cause;
      } else if (cause is LiveWalDirectorySyncException) {
        directoryFailure = true;
        circuitOpened = circuitOpened || cause.circuitOpened;
        circuitBackoff = circuitBackoff || (!cause.reportFailure && !cause.circuitOpened);
        cause = cause.cause;
      } else {
        break;
      }
    }
    final first = _firstStage == null;
    if (!first && (!circuitBackoff || _backoff)) return;
    if (first) _firstStage = stage;
    if (circuitBackoff) _backoff = true;
    final errorClass = switch (cause) {
      null => 'no_exception',
      MissingPluginException() => 'missing_plugin',
      PlatformException() => 'platform',
      FileSystemException() => 'filesystem',
      StateError() => 'state',
      FormatException() => 'format',
      ArgumentError() => 'argument',
      _ => 'other',
    };
    final platformCode = cause is PlatformException
        ? switch (cause.code) {
            'invalid_path' || 'directory_sync_failed' => cause.code,
            _ => 'other',
          }
        : 'none';
    _emit({
      'event': first ? 'first_fault' : 'first_backoff',
      'stage': stage.name,
      'first_stage': _firstStage!.name,
      'error_class': errorClass,
      'platform_code': platformCode,
      if (cause is FileSystemException && cause.osError != null) 'os_errno': cause.osError!.errorCode,
      'directory_failure': directoryFailure,
      'publication_failure': publicationFailure,
      'circuit_opened': circuitOpened,
      'circuit_backoff': circuitBackoff,
      'retention_reason': _reason(retentionReason),
      if (freeBytes != null) 'free_bytes': freeBytes,
      if (reservedBytes != null) 'reserved_bytes': reservedBytes,
      if (proposedBytes != null) 'proposed_bytes': proposedBytes,
    });
  }

  void refusal(
      {required bool stopIngressClosed,
      required bool storageBlocked,
      required String? retentionReason,
      required int bufferedCount}) {
    if (_refused) return;
    _refused = true;
    _emit({
      'event': 'first_refusal',
      'first_stage': _firstStage?.name ?? 'none',
      'stop_ingress_closed': stopIngressClosed,
      'storage_blocked': storageBlocked,
      'retention_reason': _reason(retentionReason),
      'buffered_count': bufferedCount,
    });
  }

  void _emit(Map<String, Object> fields) {
    try {
      final row = <String, Object>{'v': 1};
      row.addAll(fields);
      _sink('[PhoneWalDiag] ${jsonEncode(row)}');
    } catch (_) {
      // Observation failure must never change frame admission or RAM custody.
    }
  }
}
