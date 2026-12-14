// Guards auth mode selection and forbids emulator custom-token login for remote self-hosts.
import 'package:flutter_test/flutter_test.dart';
import 'package:omi/env/env.dart';
import 'package:omi/flavors.dart';
import 'package:omi/providers/auth_provider.dart';
import 'package:omi/services/auth_service.dart';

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

void main() {
  late Environment originalEnv;
  late AuthenticationProvider provider;

  setUpAll(() => Env.init(_TestEnvFields()));
  setUp(() {
    originalEnv = F.env;
    F.env = Environment.dev;
    provider = AuthenticationProvider(initializeListeners: false);
  });
  tearDown(() {
    provider.dispose();
    Env.clearApiBaseUrlOverrideForTesting();
    F.env = originalEnv;
  });

  test('local emulator keeps the local sign-in affordance', () {
    Env.overrideApiBaseUrl('http://127.0.0.1:8000/');
    expect(provider.usesLocalDevSignIn, isTrue);
  });

  test('opted-in remote self-host offers real provider sign-in', () {
    Env.overrideApiBaseUrl('https://selfhost.example.com/');
    expect(provider.usesLocalDevSignIn, !Env.selfHostedRemoteEnabled);
  });

  test('production keeps real provider sign-in', () {
    F.env = Environment.prod;
    expect(provider.usesLocalDevSignIn, isFalse);
  });

  test('remote self-host refuses local custom-token sign-in before HTTP', () async {
    Env.overrideApiBaseUrl('https://selfhost.example.com/');
    await expectLater(
      AuthService.instance.signInWithLocalDevToken(),
      throwsA(isA<StateError>().having(
        (error) => error.message,
        'message',
        contains('requires a Firebase Auth emulator'),
      )),
    );
  }, skip: !Env.selfHostedRemoteEnabled);
}
