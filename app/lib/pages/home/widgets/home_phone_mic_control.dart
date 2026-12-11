import 'package:flutter/material.dart';
import 'package:provider/provider.dart';

import 'package:omi/backend/preferences.dart';
import 'package:omi/pages/capture/connect.dart';
import 'package:omi/pages/episodes/live_episode_page.dart';
import 'package:omi/pages/episodes/live_episode_clock.dart';
import 'package:omi/pages/conversations/widgets/live_running_length.dart';
import 'package:omi/pages/home/device.dart';
import 'package:omi/pages/home/widgets/phone_mic_sheet.dart';
import 'package:omi/providers/capture_provider.dart';
import 'package:omi/providers/device_provider.dart';
import 'package:omi/services/experiments/pendant_absence.dart';
import 'package:omi/ui/ui.dart';
import 'package:omi/utils/device.dart';
import 'package:omi/utils/l10n_extensions.dart';
import 'package:omi/utils/other/temp.dart';

/// Discoverable phone-only entry, outside Home's scrolling/filterable conversation rows.
/// Never acquires a microphone: the existing sheet owns Start, Listening owns Finish.
class HomePhoneMicControl extends StatelessWidget {
  const HomePhoneMicControl({super.key});

  Future<void> _openSheet(BuildContext context) async {
    // Re-check at the tap boundary; ownership/admission may have changed since build.
    if (!phoneMicSheetAvailable(context)) return;
    final devices = context.read<DeviceProvider>();
    final paired = devices.pairedDevice;
    await showPhoneMicSheet(
      context,
      deviceName: paired?.name,
      deviceImage: paired == null
          ? null
          : DeviceUtils.getDeviceImagePath(
              deviceType: paired.type, modelNumber: paired.modelNumber, deviceName: paired.name),
      disconnectedSince: paired != null && PendantAbsence.isPendant(paired)
          ? PendantAbsence.instance.absenceStartedAt(SharedPreferencesUtil().uid)
          : null,
      connecting: devices.isConnecting,
      onReconnect: () => devices.reconnectSavedDeviceFromUser('phone_mic_sheet'),
      onDeviceSettings: () => routeToPage(context, const ConnectedDevice()),
      onConnectDevice: () => routeToPage(context, const ConnectDevicePage()),
    );
  }

  @override
  Widget build(BuildContext context) {
    final state = context.select<CaptureProvider, ({bool phone, bool start, DateTime? since})>((capture) => (
          phone: capture.liveCaptureSource == 'phone',
          start: capture.showPhoneMicStart,
          since: capture.liveCaptureStartedAt
        ));
    if (!state.phone && !state.start) return const SizedBox.shrink();
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: OmiSpacing.md, vertical: OmiSpacing.xs),
      child: HomePhoneMicActions(
        phone: state.phone,
        startedAt: state.since,
        onRecord: () => _openSheet(context),
        onFinish: () {
          // Navigation only: never interpret a stale Finish tap as a new Start.
          final capture = context.read<CaptureProvider>();
          routeToPage(context, LiveEpisodePage(topConversationId: capture.topConversationId));
        },
      ),
    );
  }
}

/// Presentation seam: tests can tap navigation without invoking native microphone effects.
class HomePhoneMicActions extends StatelessWidget {
  const HomePhoneMicActions(
      {super.key, required this.phone, required this.startedAt, required this.onRecord, required this.onFinish});

  final bool phone;
  final DateTime? startedAt;
  final Future<void> Function() onRecord;
  final VoidCallback onFinish;

  @override
  Widget build(BuildContext context) {
    final l10n = context.l10n;
    if (!phone) {
      return OmiButton.secondary(
        key: const Key('home_phone_mic_record'),
        label: l10n.recordWithPhoneMic,
        icon: Icons.mic_rounded,
        expand: true,
        onPressed: onRecord,
      );
    }
    return Column(
      key: const Key('home_phone_mic_active'),
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        // Wall-clock capture elapsed, NOT the last transcript segment's end.
        LiveEpisodeClock(
          clock: () => LiveRunningLength.now(),
          builder: (context, now) {
            final elapsed = startedAt == null ? null : now.difference(startedAt!).inSeconds;
            final time = elapsed == null ? l10n.unknown : OmiDuration.live(elapsed < 0 ? 0 : elapsed, l10n);
            return Text('${l10n.recording} · $time',
                key: const Key('home_phone_mic_elapsed'),
                style: OmiType.footnote.copyWith(color: OmiColors.textSecondary));
          },
        ),
        OmiButton.secondary(
          key: const Key('home_phone_mic_finish'),
          label: '${l10n.finish}…',
          icon: Icons.stop_rounded,
          expand: true,
          onPressed: onFinish,
        ),
      ],
    );
  }
}
