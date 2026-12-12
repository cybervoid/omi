part of 'capture_controller.dart';

// Observation only; lifecycle and capture ownership remain in the controller.
extension _CaptureDiagnosticObservations on CaptureController {
  void _observeCaptureMode(CapturePhase phase) {
    PhoneResourceObservations.instance.modeChanged(
        this,
        switch (phase) {
          CapturePhase.pendantLive => 'pendant_live',
          CapturePhase.pendantBatchLive => 'pendant_batch',
          CapturePhase.phoneLive => 'phone_live',
          CapturePhase.phoneBatchLive => 'phone_batch',
          _ => 'idle',
        });
  }

  void _observePhoneLifecycle(AppLifecycleState state) {
    if (PhoneCaptureDiagnostics.shared.active) {
      PhoneCaptureDiagnostics.shared.event(PhoneCaptureEvent.lifecycle, phase: state.name);
    }
  }
}
