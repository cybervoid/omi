part of 'local_wal_sync.dart';

// Owns capture-adjacent WAL diagnostic forwarding and observation payloads.
// Admission, durability and custody decisions remain in LocalWalSyncImpl.
extension _WalDiagnosticObservations on LocalWalSyncImpl {
  void _observePhoneWalFault(PhoneWalStage stage, [Object? error]) {
    if (_deviceId == 'phone-mic') _phoneWalDiag.failure(stage, error: error);
  }

  String _uploadTelemetrySource(List<Wal> wals) => ClientTelemetry.uploadSourceForBatch([
        for (final wal in wals)
          (
            storage: wal.storage.name,
            originalStorage: wal.originalStorage?.name,
            device: wal.device,
          ),
      ]);

  /// In the `upload` phase [kept] holds only the members an upload accepted (HTTP 200/202).
  void _emitWalTranscriptCoverage({
    required int generation,
    required String phase,
    List<Wal> covered = const [],
    List<Wal> kept = const [],
    String? failClosedReason,
  }) {
    if (!_isCurrent(generation)) return;
    double audioSeconds(List<Wal> wals) => wals.fold(0.0, (sum, wal) => sum + walAudioSeconds(wal));
    final fields = <String, Object?>{
      'policy': 'retain_covered_upload_gaps',
      'phase': phase,
      'retained_covered_count': covered.length,
      'retained_covered_seconds': audioSeconds(covered),
      'kept_count': kept.length,
      'kept_seconds': audioSeconds(kept),
      'kept_uploaded_count': phase == 'upload' ? kept.length : 0,
      'kept_uploaded_seconds': phase == 'upload' ? audioSeconds(kept) : 0.0,
      if (failClosedReason != null) 'fail_closed_reason': failClosedReason,
    };
    final override = _coverageTelemetryOverride;
    if (override != null) {
      override(fields);
      return;
    }
    DebugLogManager.logEvent('wal_transcript_coverage', fields);
  }

  void _observeStopDrain({required bool retry, required WalStopDrainResult result, required int lateFramesIndexed}) {
    // Record the initial result and eventual durability once, not every
    // retry while the same stopped ledger is waiting for storage.
    if (!retry || result == WalStopDrainResult.drained) {
      try {
        final event = WalStopDrain(
          lateFramesIndexed: lateFramesIndexed,
          result: result,
        );
        if (_stopDrainTelemetry case final emit?) {
          emit(event);
        } else {
          const TypedEvents().emit(event);
        }
      } catch (_) {
        /* Diagnostics never affect custody. */
      }
    }
  }

  void _observePhoneWalRefusal() {
    if (_deviceId == 'phone-mic') {
      _phoneWalDiag.refusal(
        stopIngressClosed: _stopIngressClosed,
        storageBlocked: _pendantBlockedByStorage,
        retentionReason: _retentionRisk?.reason,
        bufferedCount: _frames.length +
            _wals.where((w) => w.device == _deviceId && w.data.isNotEmpty).fold<int>(0, (n, w) => n + w.totalFrames),
      );
    }
  }
}
