package com.friend.ios

import android.app.Application
import android.content.Context
import android.os.Looper
import android.system.OsConstants
import io.flutter.util.PathUtils
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.annotation.Config
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import java.io.File
import java.io.FileDescriptor
import java.io.IOException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [36], manifest = Config.NONE, application = Application::class)
class LiveWalReceiptDurabilityChannelTest {
    private val context: Context = RuntimeEnvironment.getApplication()

    private class CapturedResult : MethodChannel.Result {
        val completed = CountDownLatch(1)
        var success = false
        var errorCode: String? = null

        override fun success(result: Any?) {
            success = true
            completed.countDown()
        }

        override fun error(errorCode: String, errorMessage: String?, errorDetails: Any?) {
            this.errorCode = errorCode
            completed.countDown()
        }

        override fun notImplemented() {
            errorCode = "not_implemented"
            completed.countDown()
        }
    }

    private fun invokeDirectorySync(path: String): CapturedResult {
        val response = CapturedResult()
        LiveWalReceiptDurabilityChannel.handle(
            context,
            MethodCall("syncDirectory", mapOf("path" to path)),
            response,
        )
        val mainLooper = shadowOf(Looper.getMainLooper())
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(5)
        var completed = false
        while (!completed && System.nanoTime() < deadline) {
            mainLooper.idle()
            completed = response.completed.await(10, TimeUnit.MILLISECONDS)
        }
        mainLooper.idle()
        assertTrue("native channel response timed out", completed || response.completed.await(1, TimeUnit.SECONDS))
        return response
    }

    @Test
    fun `accepts the path provider documents directory and its descendants`() {
        val documents = LiveWalReceiptDurabilityChannel.documentsDirectory(context)
        documents.mkdirs()
        val nested = File(documents, "nested").apply { mkdirs() }

        assertEquals(File(PathUtils.getDataDirectory(context)).canonicalFile, documents)
        assertEquals(
            documents.canonicalFile,
            LiveWalReceiptDurabilityChannel.checkedDirectory(context, documents.path),
        )
        assertEquals(nested.canonicalFile, LiveWalReceiptDurabilityChannel.checkedDirectory(context, nested.path))
        assertEquals("app_flutter", documents.name)
    }

    @Test
    fun `rejects application support and external directories`() {
        val supportDirectory = context.filesDir.apply { mkdirs() }
        val externalDirectory = File(context.cacheDir.parentFile, "outside-live-wal").apply { mkdirs() }

        assertTrue(
            supportDirectory.canonicalPath !=
                LiveWalReceiptDurabilityChannel.documentsDirectory(context).canonicalPath,
        )
        assertThrows(SecurityException::class.java) {
            LiveWalReceiptDurabilityChannel.checkedDirectory(context, supportDirectory.path)
        }
        assertThrows(SecurityException::class.java) {
            LiveWalReceiptDurabilityChannel.checkedDirectory(context, externalDirectory.path)
        }
    }

    private class RecordingOperations : LiveWalReceiptDurabilityChannel.DirectoryOperations {
        val fd = FileDescriptor()
        val calls = mutableListOf<String>()
        var openedPath: String? = null
        var openedFlags: Int? = null
        var fileMode = OsConstants.S_IFDIR
        var failAt: String? = null
        var failure: Throwable = IOException("injected native failure")

        private fun record(call: String) {
            calls.add(call)
            if (failAt == call) throw failure
        }

        override fun open(path: String, flags: Int): FileDescriptor {
            openedPath = path
            openedFlags = flags
            record("open")
            return fd
        }

        override fun mode(fd: FileDescriptor): Int {
            assertSame(this.fd, fd)
            record("fstat")
            return fileMode
        }

        override fun fsync(fd: FileDescriptor) {
            assertSame(this.fd, fd)
            record("fsync")
        }

        override fun close(fd: FileDescriptor) {
            assertSame(this.fd, fd)
            record("close")
        }
    }

    private fun withOperations(operations: RecordingOperations, block: () -> Unit) {
        val previous = LiveWalReceiptDurabilityChannel.directoryOperationsForTesting
        LiveWalReceiptDurabilityChannel.directoryOperationsForTesting = operations
        try {
            block()
        } finally {
            LiveWalReceiptDurabilityChannel.directoryOperationsForTesting = previous
        }
    }

    private fun testDirectory(): File = File(
        LiveWalReceiptDurabilityChannel.documentsDirectory(context),
        "native-fsync-test",
    ).apply { mkdirs() }

    @Test
    fun `registered handler opens read only checks the opened directory syncs and closes it`() {
        val nested = testDirectory()
        val operations = RecordingOperations()
        withOperations(operations) {
            val response = invokeDirectorySync(nested.path)
            assertTrue(response.success)
            assertEquals(null, response.errorCode)
            assertEquals(nested.canonicalPath, operations.openedPath)
            assertEquals(OsConstants.O_RDONLY, operations.openedFlags)
            assertEquals(listOf("open", "fstat", "fsync", "close"), operations.calls)
        }
    }

    @Test
    fun `rejects an opened regular file without claiming a directory barrier`() {
        // The path passes confinement, but the opened descriptor must also be a directory.
        val nested = testDirectory()
        val operations = RecordingOperations().apply { fileMode = OsConstants.S_IFREG }
        withOperations(operations) {
            val response = invokeDirectorySync(nested.path)
            assertEquals(false, response.success)
            assertEquals("directory_sync_failed", response.errorCode)
            assertEquals(listOf("open", "fstat", "close"), operations.calls)
        }
    }

    @Test
    fun `open failure never tries to close an unacquired descriptor`() {
        val nested = testDirectory()
        val operations = RecordingOperations().apply { failAt = "open" }
        withOperations(operations) {
            assertThrows(IOException::class.java) {
                LiveWalReceiptDurabilityChannel.syncDirectory(context, nested.path)
            }
            assertEquals(listOf("open"), operations.calls)
        }
    }

    @Test
    fun `stat sync and close failures cannot report success and always close acquired descriptors`() {
        val nested = testDirectory()
        for (stage in listOf("fstat", "fsync", "close")) {
            val operations = RecordingOperations().apply { failAt = stage }
            withOperations(operations) {
                val response = invokeDirectorySync(nested.path)
                assertEquals(false, response.success)
                assertEquals("directory_sync_failed", response.errorCode)
                val expected = if (stage == "fstat") {
                    listOf("open", "fstat", "close")
                } else {
                    listOf("open", "fstat", "fsync", "close")
                }
                assertEquals(expected, operations.calls)
            }
        }
    }

    @Test
    fun `registered handler rejects paths outside documents`() {
        val outside = File(context.cacheDir.parentFile, "outside-live-wal-sync").apply { mkdirs() }

        val response = invokeDirectorySync(outside.path)
        assertEquals("invalid_path", response.errorCode)
        assertEquals(false, response.success)
    }

    @Test
    fun `registered handler replies when directory sync throws an Error`() {
        val nested = testDirectory()
        val operations = RecordingOperations().apply {
            failAt = "fsync"
            failure = LinkageError("injected native fsync error")
        }
        withOperations(operations) {
            val response = invokeDirectorySync(nested.path)
            assertEquals("directory_sync_failed", response.errorCode)
            assertEquals(false, response.success)
            assertEquals(listOf("open", "fstat", "fsync", "close"), operations.calls)
        }
    }
}
