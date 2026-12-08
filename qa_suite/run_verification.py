import os
import sys
import unittest

suite_directory = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if suite_directory not in sys.path:
    sys.path.insert(0, suite_directory)


def execute_all_verifications():
    loader_engine = unittest.TestLoader()
    suite_collector = unittest.TestSuite()

    from qa_suite.test_settings import TestSettingsValidation
    from qa_suite.test_fault_detection import TestFaultDetection
    from qa_suite.test_failover_engine import TestFailoverEngine
    from qa_suite.test_http_gateway import TestHttpGateway
    from qa_suite.test_history import TestTaskHistory
    from qa_suite.test_verification import TestHumanVerificationFlow
    from qa_suite.test_stop_execution import TestStopExecution
    from qa_suite.test_document_context import TestDocumentContextFeature
    from qa_suite.test_resilient_execution import (
        TestNavigationAndFailoverResilience,
        TestReplHelpersAndWorkspace,
    )
    from qa_suite.test_bug_fixes_regression import TestBugFixesRegression
    from qa_suite.test_multi_browser_and_deployment import TestMultiBrowserAndDeployment
    from qa_suite.test_extension_mode import (
        TestExtensionBundleAndManifest,
        TestExtensionPlannerAndEndpoint,
        TestFrontendAndExtensionScripts,
    )
    from qa_suite.test_auth_and_isolation import (
        TestEmailValidationAndPasswordAuth,
        TestGoogleOAuthFlow,
        TestIsolationAnonymousEphemeralDocAndTop10,
        TestFrontendAuthAndIsolationUI,
        TestUserOwnApiKeysAndIsolation,
    )
    from qa_suite.test_speed_optimizations import TestSpeedOptimizations

    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestSettingsValidation))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestFaultDetection))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestFailoverEngine))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestHttpGateway))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestTaskHistory))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestHumanVerificationFlow))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestStopExecution))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestDocumentContextFeature))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestReplHelpersAndWorkspace))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestNavigationAndFailoverResilience))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestBugFixesRegression))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestMultiBrowserAndDeployment))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestExtensionBundleAndManifest))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestExtensionPlannerAndEndpoint))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestFrontendAndExtensionScripts))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestEmailValidationAndPasswordAuth))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestGoogleOAuthFlow))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestIsolationAnonymousEphemeralDocAndTop10))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestFrontendAuthAndIsolationUI))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestUserOwnApiKeysAndIsolation))
    suite_collector.addTests(loader_engine.loadTestsFromTestCase(TestSpeedOptimizations))

    runner_engine = unittest.TextTestRunner(verbosity=2)
    suite_summary = runner_engine.run(suite_collector)
    return suite_summary.wasSuccessful()


if __name__ == "__main__":
    all_passed = execute_all_verifications()
    sys.exit(0 if all_passed else 1)
