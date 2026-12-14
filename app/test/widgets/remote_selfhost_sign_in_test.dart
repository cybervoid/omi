// Verifies real onboarding buttons and callbacks agree with local/remote/production auth modes.
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';

import 'package:omi/env/env.dart';
import 'package:omi/flavors.dart';
import 'package:omi/pages/onboarding/auth.dart';
import 'package:omi/providers/auth_provider.dart';

import '../helpers/render_shells.dart';

class _TestEnvFields implements EnvFields {
  @override
  String? get apiBaseUrl => null;
  @override
  String? get posthogApiKey => null;
  @override
  String? get intercomAppId => null;
  @override
  String? get intercomIOSApiKey => null;
  @override
  String? get intercomAndroidApiKey => null;
  @override
  String? get googleClientId => null;
  @override
  String? get googleClientSecret => null;
  @override
  bool? get useWebAuth => false;
  @override
  bool? get useAuthCustomToken => false;
}

class _SignInProbe extends AuthenticationProvider {
  _SignInProbe() : super(initializeListeners: false);

  int googleTaps = 0;
  int localTaps = 0;

  @override
  Future<void> onGoogleSignIn(Function() onSignIn) async => googleTaps++;

  @override
  Future<void> onLocalDevSignIn(Function() onSignIn) async => localTaps++;
}

void main() {
  late Environment originalEnv;

  setUpAll(() async {
    Env.init(_TestEnvFields());
    await loadFonts();
  });
  setUp(() => originalEnv = F.env);
  tearDown(() {
    Env.clearApiBaseUrlOverrideForTesting();
    F.env = originalEnv;
  });

  for (final mode in ['local emulator', 'remote self-host', 'production']) {
    testWidgets('$mode renders and routes the correct sign-in button', (tester) async {
      F.env = mode == 'production' ? Environment.prod : Environment.dev;
      Env.overrideApiBaseUrl(
        mode == 'local emulator' ? 'http://127.0.0.1:8000/' : 'https://selfhost.example.com/',
      );
      final provider = _SignInProbe();
      final usesLocal = mode == 'local emulator' || (mode == 'remote self-host' && !Env.selfHostedRemoteEnabled);
      await pumpOnboardingShell(
        tester,
        AuthComponent(onSignIn: () {}, debugShowAppleSignIn: true),
        platform: TargetPlatform.android,
        providers: [ChangeNotifierProvider<AuthenticationProvider>.value(value: provider)],
      );
      expect(provider.usesLocalDevSignIn, usesLocal);
      expect(find.text('Sign in (local dev)'), usesLocal ? findsOneWidget : findsNothing);
      expect(find.text('Sign in with Google'), usesLocal ? findsNothing : findsOneWidget);
      expect(find.text('Sign in with Apple'), usesLocal ? findsNothing : findsOneWidget);
      await captureRenderFrame(tester, 'sign-in-${mode.replaceAll(' ', '-')}');
      await tester.tap(find.text(usesLocal ? 'Sign in (local dev)' : 'Sign in with Google'));
      await tester.pump();
      expect(provider.localTaps, usesLocal ? 1 : 0);
      expect(provider.googleTaps, usesLocal ? 0 : 1);
      // Dispose the widget before its notifier so the production clearance is released.
      await tester.pumpWidget(const SizedBox.shrink());
      provider.dispose();
    });
  }
}
