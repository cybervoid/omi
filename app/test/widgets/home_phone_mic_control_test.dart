import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';

import 'package:omi/backend/schema/bt_device/bt_device.dart';
import 'package:omi/l10n/app_localizations.dart';
import 'package:omi/pages/conversations/widgets/live_running_length.dart';
import 'package:omi/pages/home/widgets/home_phone_mic_control.dart';
import 'package:omi/providers/capture_provider.dart';
import 'package:omi/providers/device_provider.dart';
import 'package:omi/ui/ui.dart';

// Deliberately not a production capture constructor: no mic, auth, network or WAL.
class _Capture extends ChangeNotifier implements CaptureProvider {
  bool allowed = true;
  bool phone = false;
  DateTime? since;
  int starts = 0;
  @override
  bool get showPhoneMicStart => allowed;
  @override
  String? get liveCaptureSource => phone ? 'phone' : null;
  @override
  DateTime? get liveCaptureStartedAt => since;
  @override
  Future<void> startPhoneMic() async {
    starts++;
    fail('UI test must not start a microphone');
  }

  void changed() => notifyListeners();
  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

class _Device extends ChangeNotifier implements DeviceProvider {
  @override
  BtDevice? get pairedDevice => null;
  @override
  bool get isConnecting => false;
  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

Widget _app(Widget child) => MaterialApp(
      theme: buildOmiTheme(),
      localizationsDelegates: AppLocalizations.localizationsDelegates,
      supportedLocales: AppLocalizations.supportedLocales,
      home: Scaffold(body: child),
    );

void main() {
  final now = DateTime(2026, 12, 11, 12);
  final oldClock = LiveRunningLength.now;
  setUp(() {
    LiveRunningLength.now = () => now;
  });
  tearDown(() {
    LiveRunningLength.now = oldClock;
  });

  testWidgets('Home Record opens existing sheet, never starts the mic; live gate withdraws Start', (tester) async {
    final capture = _Capture();
    final devices = _Device();
    await tester.pumpWidget(MultiProvider(providers: [
      ChangeNotifierProvider<CaptureProvider>.value(value: capture),
      ChangeNotifierProvider<DeviceProvider>.value(value: devices),
    ], child: _app(const HomePhoneMicControl())));
    expect(find.byKey(const Key('home_phone_mic_record')), findsOneWidget);
    expect(find.byKey(const Key('phone_mic_sheet_start')), findsNothing);
    await tester.tap(find.byKey(const Key('home_phone_mic_record')));
    await tester.pump();
    await tester.pump(const Duration(seconds: 1));
    expect(find.byKey(const Key('phone_mic_sheet_start')), findsOneWidget);
    expect(capture.starts, 0);
    capture.allowed = false;
    capture.changed();
    await tester.pump();
    expect(find.byKey(const Key('phone_mic_sheet_start')), findsNothing);
    expect(find.byKey(const Key('home_phone_mic_record')), findsNothing);
    expect(capture.starts, 0);
    await tester.pumpWidget(const SizedBox());
    capture.dispose();
    devices.dispose();
  });

  testWidgets('Phone ownership shows Finish even with admission closed and no transcript', (tester) async {
    final capture = _Capture()
      ..allowed = false
      ..phone = true
      ..since = now.subtract(const Duration(minutes: 5));
    await tester.pumpWidget(
        ChangeNotifierProvider<CaptureProvider>.value(value: capture, child: _app(const HomePhoneMicControl())));
    expect(find.byKey(const Key('home_phone_mic_finish')), findsOneWidget);
    expect(find.text('Recording · 5m'), findsOneWidget);
    expect(find.byKey(const Key('home_phone_mic_record')), findsNothing);
    capture.phone = false;
    capture.changed();
    await tester.pump();
    expect(find.byKey(const Key('home_phone_mic_active')), findsNothing);
    expect(find.byKey(const Key('home_phone_mic_record')), findsNothing);
    expect(capture.starts, 0);
    await tester.pumpWidget(const SizedBox());
    capture.dispose();
  });

  testWidgets('Finish navigates only; never invokes the Record callback, at 200 percent text', (tester) async {
    tester.view.physicalSize = const Size(320, 640);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    var records = 0;
    var finishes = 0;
    await tester.pumpWidget(_app(MediaQuery(
      data: const MediaQueryData(textScaler: TextScaler.linear(2)),
      child: Padding(
          padding: const EdgeInsets.all(16),
          child: HomePhoneMicActions(
            phone: true,
            startedAt: now.subtract(const Duration(minutes: 5)),
            onRecord: () async {
              records++;
            },
            onFinish: () {
              finishes++;
            },
          )),
    )));
    final semantics = tester.ensureSemantics();
    expect(find.text('Finish…'), findsOneWidget);
    await tester.tap(find.byKey(const Key('home_phone_mic_finish')));
    await tester.pump();
    expect(finishes, 1);
    expect(records, 0);
    expect(tester.getSize(find.byKey(const Key('home_phone_mic_finish'))).height, greaterThanOrEqualTo(44));
    expect(tester.takeException(), isNull);
    semantics.dispose();
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets('Unknown start is not invented elapsed; a future start clamps to zero', (tester) async {
    Future<void> show(DateTime? start) => tester.pumpWidget(_app(HomePhoneMicActions(
          phone: true,
          startedAt: start,
          onRecord: () async {},
          onFinish: () {},
        )));
    await show(null);
    expect(find.text('Recording · Unknown'), findsOneWidget);
    await show(now.add(const Duration(seconds: 10)));
    expect(find.text('Recording · 0s'), findsOneWidget);
    await tester.pumpWidget(const SizedBox());
  });
}
