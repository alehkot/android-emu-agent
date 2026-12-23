package dev.androidemu.jdibridge

import com.sun.jdi.BooleanValue
import com.sun.jdi.DoubleValue
import com.sun.jdi.FloatValue
import com.sun.jdi.Location
import com.sun.jdi.ObjectReference
import com.sun.jdi.PrimitiveValue
import com.sun.jdi.ReferenceType
import com.sun.jdi.StringReference
import com.sun.jdi.ThreadReference
import com.sun.jdi.Value
import com.sun.jdi.VirtualMachine
import com.sun.jdi.event.BreakpointEvent
import com.sun.jdi.event.ClassPrepareEvent
import com.sun.jdi.event.ExceptionEvent
import com.sun.jdi.request.BreakpointRequest
import com.sun.jdi.request.ClassPrepareRequest
import com.sun.jdi.request.EventRequest
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put

internal class JdiBreakpointService(
    private val state: JdiSessionState,
    private val threadControlService: JdiThreadControlService,
    private val frameValueService: JdiFrameValueService,
    private val emitEvent: (String, JsonObject) -> Unit,
) {
    companion object {
        private const val ERR_BREAKPOINT_INVALID_LINE = "ERR_BREAKPOINT_INVALID_LINE"
        private const val ERR_CONDITION_SYNTAX = "ERR_CONDITION_SYNTAX"
        private val BOXED_TYPES =
            setOf("Boolean", "Byte", "Character", "Short", "Integer", "Long", "Float", "Double")
                .map { "java.lang.$it" }
                .toSet()
    }

    fun setBreakpoint(
        machine: VirtualMachine,
        classPattern: String,
        line: Int,
        condition: String? = null,
        logMessage: String? = null,
        captureStack: Boolean = false,
        stackMaxFrames: Int = JdiSession.DEFAULT_LOGPOINT_STACK_FRAMES,
    ): JsonElement {
        if (line <= 0) {
            throw RpcException(INVALID_PARAMS, "line must be > 0")
        }
        if (stackMaxFrames <= 0) {
            throw RpcException(INVALID_PARAMS, "stack_max_frames must be > 0")
        }
        if (captureStack && logMessage.isNullOrBlank()) {
            throw RpcException(
                INVALID_PARAMS,
                "capture_stack requires a non-suspending logpoint (--log-message)",
            )
        }
        val normalizedCondition = condition?.trim()
        if (normalizedCondition != null && normalizedCondition.isEmpty()) {
            throw RpcException(INVALID_PARAMS, "$ERR_CONDITION_SYNTAX: condition must not be blank")
        }
        val compiledCondition =
            if (normalizedCondition != null) {
                try {
                    ConditionExpression.parse(normalizedCondition)
                } catch (e: ConditionSyntaxException) {
                    throw RpcException(
                        INVALID_PARAMS,
                        "$ERR_CONDITION_SYNTAX: ${e.message ?: "invalid condition"}",
                    )
                }
            } else {
                null
            }

        return synchronized(state.lock) {
            val entry =
                BreakpointState(
                    id = state.nextBreakpointId++,
                    classPattern = classPattern,
                    line = line,
                    condition = normalizedCondition,
                    compiledCondition = compiledCondition,
                    logMessage = logMessage,
                    captureStack = captureStack,
                    stackMaxFrames = stackMaxFrames,
                )
            state.breakpoints[entry.id] = entry
            // Watch for the class before looking for it, so that it cannot load in between.
            entry.prepareRequest = watchClass(machine, classPattern)
            val loaded = loadedTypes(machine, classPattern)
            val bound = bind(machine, entry, loaded)
            if (loaded.isNotEmpty() && '*' !in classPattern) {
                stopWatching(machine, entry)
                if (!bound) {
                    state.breakpoints.remove(entry.id)
                    throw RpcException(
                        INVALID_PARAMS,
                        "$ERR_BREAKPOINT_INVALID_LINE: no executable code at $classPattern:$line",
                    )
                }
            }
            describe(entry)
        }
    }

    fun removeBreakpoint(machine: VirtualMachine, breakpointId: Int): JsonElement {
        if (breakpointId <= 0) {
            throw RpcException(INVALID_PARAMS, "breakpoint_id must be > 0")
        }

        val entry =
            synchronized(state.lock) { state.breakpoints.remove(breakpointId) }
                ?: throw RpcException(INVALID_REQUEST, "Unknown breakpoint_id: $breakpointId")
        delete(machine, entry.requests + entry.prepareRequest)

        return buildJsonObject {
            put("status", "removed")
            put("breakpoint_id", breakpointId)
        }
    }

    fun listBreakpoints(): JsonElement =
        synchronized(state.lock) {
            buildJsonObject {
                put("count", state.breakpoints.size)
                put("breakpoints", JsonArray(state.breakpoints.values.map(::describe)))
            }
        }

    /** A pattern with `*` is compared with the name of the exception's own class at each throw. */
    fun setExceptionBreakpoint(
        machine: VirtualMachine,
        classPattern: String,
        caught: Boolean,
        uncaught: Boolean,
    ): JsonElement {
        if (!caught && !uncaught) {
            throw RpcException(INVALID_PARAMS, "At least one of caught or uncaught must be true")
        }

        return synchronized(state.lock) {
            val entry =
                ExceptionBreakpointState(
                    id = state.nextBreakpointId++,
                    classPattern = classPattern.ifEmpty { "*" },
                    caught = caught,
                    uncaught = uncaught,
                )
            state.exceptionBreakpoints[entry.id] = entry
            if ('*' in entry.classPattern) {
                bindException(machine, entry, null)
            } else {
                entry.prepareRequest = watchClass(machine, classPattern)
                loadedTypes(machine, classPattern).firstOrNull()?.let { bindException(machine, entry, it) }
            }
            describe(entry)
        }
    }

    fun removeExceptionBreakpoint(machine: VirtualMachine, breakpointId: Int): JsonElement {
        if (breakpointId <= 0) {
            throw RpcException(INVALID_PARAMS, "breakpoint_id must be > 0")
        }

        val entry =
            synchronized(state.lock) { state.exceptionBreakpoints.remove(breakpointId) }
                ?: throw RpcException(INVALID_REQUEST, "Unknown exception breakpoint_id: $breakpointId")
        delete(machine, listOf(entry.request, entry.prepareRequest))

        return buildJsonObject {
            put("status", "removed")
            put("breakpoint_id", breakpointId)
        }
    }

    fun listExceptionBreakpoints(): JsonElement =
        synchronized(state.lock) {
            buildJsonObject {
                put("count", state.exceptionBreakpoints.size)
                put(
                    "exception_breakpoints",
                    JsonArray(state.exceptionBreakpoints.values.map(::describe)),
                )
            }
        }

    fun handleClassPrepareEvent(machine: VirtualMachine, event: ClassPrepareEvent) {
        val type = event.referenceType()
        val updates = mutableListOf<Pair<String, JsonObject>>()
        synchronized(state.lock) {
            for (entry in state.exceptionBreakpoints.values) {
                if (entry.prepareRequest == null || !classMatcher(entry.classPattern)(type.name())) continue
                bindException(machine, entry, type)
                updates += "exception_breakpoint_resolved" to describe(entry)
            }
            for (entry in state.breakpoints.values) {
                if (entry.prepareRequest == null || !classMatcher(entry.classPattern)(type.name())) continue
                val bound = bind(machine, entry, listOf(type))
                // A pattern can match classes that load later, an exact name cannot.
                if ('*' !in entry.classPattern) {
                    stopWatching(machine, entry)
                    if (!bound) {
                        entry.status = "invalid"
                        updates += "breakpoint_invalid" to describe(entry)
                    }
                }
                if (bound) {
                    updates += "breakpoint_resolved" to describe(entry)
                }
            }
        }
        for ((name, payload) in updates) {
            emitEvent(name, payload)
        }
    }

    fun handleExceptionEvent(event: ExceptionEvent): Boolean {
        val requestId = event.request()?.getProperty("breakpoint_id") as? Int ?: return true
        val entry = synchronized(state.lock) { state.exceptionBreakpoints[requestId] } ?: return true
        val thread = event.thread()
        val exceptionRef = event.exception()

        val rawClassName =
            try {
                exceptionRef.referenceType().name()
            } catch (_: Exception) {
                "<unknown>"
            }
        if ('*' in entry.classPattern && !classMatcher(entry.classPattern)(rawClassName)) return true

        val caught = isCaughtByApp(event)
        val wanted = if (caught) entry.caught else entry.uncaught
        if (!wanted) return true

        val exceptionMessage =
            try {
                val msgField = exceptionRef.referenceType().fieldByName("detailMessage")
                if (msgField != null) {
                    val msgValue = exceptionRef.getValue(msgField)
                    (msgValue as? StringReference)?.value()
                } else {
                    null
                }
            } catch (_: Exception) {
                null
            }

        val throwLocation = formatLocation(event.location())
        val catchLocation = event.catchLocation()?.let { formatLocation(it) }

        val stopped = frameValueService.buildStoppedPayload(thread, event.location())

        reportStop(
            thread,
            "exception_hit",
            buildJsonObject {
                put("breakpoint_id", requestId)
                put("exception_class", state.mapping?.deobfuscateClass(rawClassName) ?: rawClassName)
                if (exceptionMessage != null) {
                    put("exception_message", exceptionMessage)
                }
                put("throw_location", throwLocation)
                if (catchLocation != null) {
                    put("catch_location", catchLocation)
                } else {
                    put("catch_location", JsonNull)
                }
                put("caught", caught)
                for ((key, value) in stopped) {
                    put(key, value)
                }
            },
        )

        return false
    }

    fun handleBreakpointEvent(event: BreakpointEvent): Boolean {
        // A hit can still be queued when its breakpoint is removed.
        val entry =
            synchronized(state.lock) { state.breakpoints[event.request()?.getProperty("breakpoint_id")] }
                ?: return true
        val locationText = formatLocation(event.location())
        val thread = event.thread()

        if (entry.compiledCondition != null) {
            when (val result = evaluateCondition(thread, entry.compiledCondition)) {
                ConditionResult.TRUE -> {
                    // proceed
                }
                ConditionResult.FALSE -> return true
                is ConditionResult.ERROR -> {
                    emitEvent(
                        "breakpoint_condition_error",
                        buildJsonObject {
                            put("breakpoint_id", entry.id)
                            put("condition", entry.condition)
                            put("error", result.message)
                            put("location", locationText)
                        },
                    )
                    return true
                }
            }
        }

        if (!entry.logMessage.isNullOrBlank()) {
            val hitCount =
                synchronized(state.lock) {
                    entry.location = locationText
                    ++entry.hitCount
                }
            val message = frameValueService.evaluateLogMessage(thread, entry.logMessage, hitCount)
            val timestampMs = System.currentTimeMillis()
            val stack =
                if (entry.captureStack) {
                    frameValueService.buildLogpointStack(thread, entry.stackMaxFrames)
                } else {
                    null
                }

            emitEvent(
                "logpoint_hit",
                buildJsonObject {
                    put("breakpoint_id", entry.id)
                    put("message", message.value)
                    put("truncated", message.truncated)
                    put("hit_count", hitCount)
                    put("location", locationText)
                    put("thread", thread.name())
                    put("timestamp_ms", timestampMs)
                    if (stack != null) {
                        put("stack", stack)
                    }
                },
            )

            return true
        }

        val stopped = frameValueService.buildStoppedPayload(thread, event.location())
        synchronized(state.lock) { entry.location = locationText }

        reportStop(
            thread,
            "breakpoint_hit",
            buildJsonObject {
                put("breakpoint_id", entry.id)
                if (entry.condition != null) {
                    put("condition", entry.condition)
                }
                for ((key, value) in stopped) {
                    put(key, value)
                }
            },
        )

        return false
    }

    fun clearBreakpointRequests(machine: VirtualMachine) {
        synchronized(state.lock) {
            delete(machine, state.breakpoints.values.flatMap { it.requests + it.prepareRequest })
            delete(machine, state.exceptionBreakpoints.values.flatMap { listOf(it.request, it.prepareRequest) })
            state.breakpoints.clear()
            state.exceptionBreakpoints.clear()
        }
    }

    /**
     * Android's own code catches nearly everything that an app's callback throws, but only to clean up
     * and throw it again. So an exception that passes through the app's code crashes the app, even if
     * system code catches it. One that stays within system code does not.
     */
    private fun isCaughtByApp(event: ExceptionEvent): Boolean {
        val catcher = event.catchLocation() ?: return false
        if (isAppCode(catcher)) return true
        return event.thread().frames().map { it.location() }
            .takeWhile { it.method() != catcher.method() }
            .none(::isAppCode)
    }

    /** Tells the app and its libraries from the system's classes, which have no class loader. */
    private fun isAppCode(location: Location) = location.declaringType().classLoader() != null

    /** Reports a stop. A step of the same thread cannot go on from here, so it ends with this stop. */
    private fun reportStop(thread: ThreadReference, type: String, payload: JsonObject) {
        val step = threadControlService.markStopped(thread)
        emitEvent(type, payload)
        if (step != null) {
            threadControlService.endStep(step, JsonObject(payload + ("stopped_by" to JsonPrimitive(type))))
        }
    }

    private sealed class ConditionResult {
        data object TRUE : ConditionResult()
        data object FALSE : ConditionResult()
        data class ERROR(val message: String) : ConditionResult()
    }

    private fun evaluateCondition(
        thread: ThreadReference,
        condition: ConditionExpression,
    ): ConditionResult {
        return try {
            val frame = thread.frame(0)
            val matched =
                condition.evaluate { path ->
                    toConditionRuntimeValue(frameValueService.resolveValuePath(frame, path))
                }
            if (matched) ConditionResult.TRUE else ConditionResult.FALSE
        } catch (e: Exception) {
            ConditionResult.ERROR(e.message ?: "condition evaluation failed")
        }
    }

    private fun toConditionRuntimeValue(value: Value?): ConditionExpression.RuntimeValue {
        if (value == null) {
            return ConditionExpression.RuntimeValue.Null
        }
        return when (value) {
            is BooleanValue -> ConditionExpression.RuntimeValue.Bool(value.value())
            is FloatValue, is DoubleValue ->
                ConditionExpression.RuntimeValue.Number((value as PrimitiveValue).doubleValue())
            is PrimitiveValue ->
                ConditionExpression.RuntimeValue.Number(value.doubleValue(), value.longValue())
            is StringReference -> ConditionExpression.RuntimeValue.Text(value.value())
            is ObjectReference -> {
                val type = value.referenceType()
                if (type.name() in BOXED_TYPES) {
                    toConditionRuntimeValue(value.getValue(type.fieldByName("value")))
                } else {
                    ConditionExpression.RuntimeValue.Object(type.name())
                }
            }
            else -> ConditionExpression.RuntimeValue.Object()
        }
    }

    private fun describe(bp: BreakpointState): JsonObject =
        buildJsonObject {
            put("status", bp.status)
            put("breakpoint_id", bp.id)
            put("class_pattern", bp.classPattern)
            put("line", bp.line)
            when (bp.status) {
                "pending" -> put("reason", "class_not_loaded")
                "invalid" -> put("reason", "no_executable_code")
                else -> put("location", bp.location)
            }
            if (bp.condition != null) {
                put("condition", bp.condition)
            }
            if (bp.logMessage != null) {
                put("log_message", bp.logMessage)
                put("capture_stack", bp.captureStack)
                put("stack_max_frames", bp.stackMaxFrames)
                put("hit_count", bp.hitCount)
            }
        }

    private fun describe(bp: ExceptionBreakpointState): JsonObject =
        buildJsonObject {
            put("status", bp.status)
            put("breakpoint_id", bp.id)
            put("class_pattern", bp.classPattern)
            put("caught", bp.caught)
            put("uncaught", bp.uncaught)
            if (bp.status == "pending") {
                put("reason", "class_not_loaded")
            }
        }

    private fun watchClass(machine: VirtualMachine, classPattern: String): ClassPrepareRequest =
        machine.eventRequestManager().createClassPrepareRequest().apply {
            addClassFilter(classFilter(classPattern))
            // Hold the thread until the breakpoint is set, or the code runs without it.
            setSuspendPolicy(EventRequest.SUSPEND_EVENT_THREAD)
            enable()
        }

    private fun stopWatching(machine: VirtualMachine, entry: BreakpointState) {
        delete(machine, listOf(entry.prepareRequest))
        entry.prepareRequest = null
    }

    private fun loadedTypes(machine: VirtualMachine, classPattern: String): List<ReferenceType> {
        val matches = classMatcher(classPattern)
        return machine.allClasses().filter { matches(it.name()) && it.isPrepared }
    }

    /** Stops at the line of [entry] in every one of [types]; returns false if none has code there. */
    private fun bind(
        machine: VirtualMachine,
        entry: BreakpointState,
        types: List<ReferenceType>,
    ): Boolean {
        val added = types.flatMap { locationsOnLine(it, entry.line) } - entry.requests.map { it.location() }.toSet()
        for (location in added) {
            entry.requests +=
                machine.eventRequestManager().createBreakpointRequest(location).apply {
                    setSuspendPolicy(EventRequest.SUSPEND_EVENT_THREAD)
                    putProperty("breakpoint_id", entry.id)
                    enable()
                }
        }
        if (added.isEmpty()) return false
        entry.status = "set"
        entry.location = formatLocation(added.first())
        return true
    }

    /**
     * One location for each method with code on [line]: a one-line listener is a method of its own.
     *
     * ponytail: only the first location in a method, so that a call spread over several lines stops
     * once. The copy of a `finally` block that runs after an exception is missed; bind every
     * location if that matters.
     */
    private fun locationsOnLine(type: ReferenceType, line: Int): List<Location> =
        try {
            type.locationsOfLine(line).distinctBy { it.method() }
        } catch (_: Exception) {
            emptyList()
        }

    /** Stops at exceptions of [type], or at every exception if it is null. */
    private fun bindException(
        machine: VirtualMachine,
        entry: ExceptionBreakpointState,
        type: ReferenceType?,
    ) {
        entry.request =
            // The VM counts nearly every crash of an Android app as caught; see isCaughtByApp.
            machine.eventRequestManager().createExceptionRequest(type, true, entry.uncaught).apply {
                setSuspendPolicy(EventRequest.SUSPEND_EVENT_THREAD)
                putProperty("breakpoint_id", entry.id)
                enable()
            }
        entry.status = "set"
        delete(machine, listOf(entry.prepareRequest))
        entry.prepareRequest = null
    }

    private fun delete(machine: VirtualMachine, requests: List<EventRequest?>) {
        for (request in requests.filterNotNull()) {
            try {
                machine.eventRequestManager().deleteEventRequest(request)
            } catch (_: Exception) {
                // The VM may be gone already.
            }
        }
    }

    /** `*` stands for any text. With a mapping loaded, original class names match too. */
    private fun classMatcher(classPattern: String): (String) -> Boolean {
        val regex = classPattern.split("*").joinToString(".*") { Regex.escape(it) }.toRegex()
        val mapping = state.mapping
        return { regex.matches(it) || mapping != null && regex.matches(mapping.deobfuscateClass(it)) }
    }

    /** The VM accepts `*` only at one end of a name, so ask for more and let [classMatcher] decide. */
    private fun classFilter(classPattern: String): String {
        val mapping = state.mapping
        val prefix = classPattern.substringBefore('*')
        return when {
            '*' !in classPattern -> mapping?.obfuscateClass(classPattern) ?: classPattern
            mapping != null -> "*"
            prefix.isNotEmpty() -> "$prefix*"
            else -> "*" + classPattern.substringAfterLast('*')
        }
    }

    private fun formatLocation(location: Location): String {
        val rawClassName = location.declaringType().name()
        val className = state.mapping?.deobfuscateClass(rawClassName) ?: rawClassName
        return "$className:${location.lineNumber()}"
    }
}
