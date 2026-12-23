package dev.androidemu.jdibridge

import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.jupiter.api.AfterEach
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.Timeout
import org.junit.jupiter.api.assertThrows
import org.junit.jupiter.api.io.TempDir
import java.nio.file.Path
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import kotlin.io.path.readLines
import kotlin.io.path.writeText

/** Debugs code that runs only once, from before its class has loaded. */
@Timeout(30, unit = TimeUnit.SECONDS)
class JdiStartupBreakpointTest {
    private val target = "dev.androidemu.jdibridge.TestTargetStartup"
    private val events = LinkedBlockingQueue<JsonObject>()
    private val session = JdiSession { events.add(it.jsonObject["params"]!!.jsonObject) }
    private var process: Process? = null

    /** Holds the target from its first instruction, or with [running], only from the attach on. */
    private fun attach(running: Boolean = false): JsonElement {
        val suspend = if (running) "n" else "y"
        val started =
            ProcessBuilder(
                "${System.getProperty("java.home")}/bin/java",
                "-agentlib:jdwp=transport=dt_socket,server=y,suspend=$suspend,address=localhost:0",
                "-cp",
                System.getProperty("java.class.path"),
                target,
            ).redirectErrorStream(true).start()
        process = started
        val listening = started.inputStream.bufferedReader().lineSequence().first { "Listening" in it }
        return session.attach("localhost", listening.substringAfterLast(":").trim().toInt(), keepSuspended = true)
    }

    @AfterEach
    fun stop() {
        process?.destroyForcibly()
    }

    @Test
    fun `breakpoint stops the first run of a class that loads later`() {
        attach()
        session.setBreakpoint("$target\$Screen", lineOf("open"))
        session.resume(null)
        assertEquals("$target\$Screen:${lineOf("open")}", waitFor("breakpoint_hit").text("location"))
    }

    @Test
    fun `exception breakpoint stops the first throw of a class that loads later`() {
        attach()
        session.setExceptionBreakpoint("$target\$StartupException", caught = true, uncaught = true)
        session.resume(null)
        assertEquals("$target\$StartupException", waitFor("exception_hit").text("exception_class"))
    }

    @Test
    fun `exception pattern stops only at exceptions it matches`() {
        attach()
        session.setExceptionBreakpoint("dev.androidemu.*", caught = true, uncaught = true)
        session.resume(null)
        assertEquals("$target\$StartupException", waitFor("exception_hit").text("exception_class"))
    }

    @Test
    fun `an exception that only system code catches counts as uncaught`() {
        attach()
        session.setExceptionBreakpoint("*", caught = false, uncaught = true)
        session.resume(null)
        val hit = waitFor("exception_hit")
        assertEquals("$target\$CrashException", hit.text("exception_class"))
        assertTrue(hit.text("throw_location")!!.startsWith(target), "stopped at $hit")
        assertEquals("false", hit.text("caught"))
    }

    @Test
    fun `resume does not run past the next stop`() {
        stopInOpen()
        session.resume(null)
        waitFor("breakpoint_hit")
        assertEquals("2", session.evaluate("main", 0, "times").jsonObject.text("result"))
        session.resume("main")
        waitFor("breakpoint_hit")
        assertEquals("3", session.evaluate("main", 0, "times").jsonObject.text("result"))
    }

    @Test
    fun `breakpoint on a one-line listener stops when it is created and when it runs`() {
        attach()
        session.setBreakpoint(target, lineOf("listener"))
        session.resume(null)
        assertEquals("main", waitFor("breakpoint_hit").text("method"))
        session.resume(null)
        assertTrue("lambda" in waitFor("breakpoint_hit").text("method")!!)
    }

    @Test
    fun `breakpoint on a call spread over several lines stops once`() {
        attach()
        session.setBreakpoint(target, lineOf("spread"), logMessage = "spread")
        session.setBreakpoint(target, lineOf("nested"))
        session.resume(null)
        waitFor("logpoint_hit")
        val next = generateSequence { events.poll(5, TimeUnit.SECONDS) }.first { it.text("type")!!.endsWith("_hit") }
        assertEquals("breakpoint_hit", next.text("type"))
    }

    @Test
    fun `class pattern with a dollar sign matches nested classes`() {
        attach()
        session.setBreakpoint("$target\$*", lineOf("open"))
        session.resume(null)
        assertEquals("open", waitFor("breakpoint_hit").text("method"))
    }

    @Test
    fun `class pattern also covers matching classes that load after the first`() {
        attach()
        session.setBreakpoint("*TestTargetStart*", lineOf("nested"))
        session.resume(null)
        assertEquals("main", waitFor("breakpoint_hit").text("method"))
        session.resume(null)
        assertTrue("$target$" in waitFor("breakpoint_hit").text("location")!!)
    }

    @Test
    fun `original class name works with a mapping`(@TempDir folder: Path) {
        attach()
        val mapping = folder.resolve("mapping.txt")
        mapping.writeText("com.example.Home -> $target\$Screen:\n")
        session.loadMapping(mapping.toString())
        session.setBreakpoint("com.example.Home", lineOf("open"))
        session.resume(null)
        assertEquals("com.example.Home:${lineOf("open")}", waitFor("breakpoint_hit").text("location"))
    }

    @Test
    fun `step over a call ends at a breakpoint inside it`() {
        attach()
        session.setBreakpoint(target, lineOf("call"))
        val inside = session.setBreakpoint("$target\$Screen", lineOf("open")).jsonObject
        session.resume(null)
        waitFor("breakpoint_hit")
        val step = session.stepOver("main", timeoutSeconds = 5.0).jsonObject
        assertEquals("stopped", step.text("status"))
        assertEquals("breakpoint_hit", step.text("stopped_by"))
        assertEquals(inside.text("breakpoint_id"), step.text("breakpoint_id"))
    }

    @Test
    fun `this and its fields can be read`() {
        stopInOpen()
        assertEquals("0", session.evaluate("main", 0, "this.opened").jsonObject.text("result"))
        val unknown = assertThrows<RpcException> { session.inspectVariable("main", 0, "opened", 1) }
        assertEquals("ERR_VARIABLE_NOT_FOUND: no variable 'opened' in this frame, which has: this, times", unknown.message)
    }

    @Test
    fun `condition reads boxed values and compares longs exactly`() {
        stopInOpen(condition = "this.badge == -1 && this.id == ${Long.MAX_VALUE} && this.id != ${Long.MAX_VALUE - 1}")
    }

    @Test
    fun `status names the threads that are stopped`() {
        stopAt(target, "call")
        val stopped = session.status().jsonObject
        assertEquals("true", stopped.text("suspended"))
        assertEquals(listOf("main"), stopped["suspended_threads"]!!.jsonArray.map { it.jsonPrimitive.content })
        session.resume(null)
        assertEquals("false", session.status().jsonObject.text("suspended"))
    }

    @Test
    fun `attach can hold a VM that is already running`() {
        assertEquals("true", attach(running = true).jsonObject.text("suspended"))
        session.resume(null)
        assertEquals("false", session.status().jsonObject.text("suspended"))
    }

    private fun stopInOpen(condition: String? = null) = stopAt("$target\$Screen", "open", condition)

    private fun stopAt(className: String, line: String, condition: String? = null) {
        attach()
        session.setBreakpoint(className, lineOf(line), condition)
        session.resume(null)
        waitFor("breakpoint_hit")
    }

    private fun lineOf(name: String): Int {
        val source = Path.of("src/test/kotlin", target.replace('.', '/') + ".kt").readLines()
        return source.indexOfFirst { it.endsWith("// LINE $name") } + 1
    }

    private fun waitFor(type: String): JsonObject {
        while (true) {
            val event = events.poll(5, TimeUnit.SECONDS) ?: throw AssertionError("No $type event")
            if (event.text("type") == type) return event
        }
    }

    private fun JsonObject.text(key: String): String? = this[key]?.jsonPrimitive?.content
}
