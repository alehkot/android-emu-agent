package dev.androidemu.jdibridge

import com.sun.jdi.AbsentInformationException
import com.sun.jdi.ArrayReference
import com.sun.jdi.CharValue
import com.sun.jdi.IntegerValue
import com.sun.jdi.ObjectReference
import com.sun.jdi.PrimitiveValue
import com.sun.jdi.StackFrame
import com.sun.jdi.StringReference
import com.sun.jdi.ThreadReference
import com.sun.jdi.Value
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put

/**
 * Serializes frame locals with bounded depth and token budget controls.
 */
class Inspector(
    private val maxStringLength: Int = 200,
    private val maxCollectionItems: Int = 10,
    private val maxObjectFields: Int = 10,
) {
    private val noopObjectIdProvider: (ObjectReference) -> String = { "" }

    fun inspectFrame(
        thread: ThreadReference,
        frameIndex: Int = 0,
        tokenBudget: Int = TokenBudget.DEFAULT_MAX_TOKENS,
        objectIdProvider: (ObjectReference) -> String = noopObjectIdProvider,
        mapping: ProguardMapping? = null,
    ): JsonObject {
        if (frameIndex < 0) {
            throw RpcException(INVALID_PARAMS, "frame_index must be >= 0")
        }

        if (!thread.isSuspended) {
            return buildJsonObject {
                put("locals", buildJsonArray { })
                put("token_usage_estimate", 0)
                put("truncated", false)
            }
        }

        val frameCount = try {
            thread.frameCount()
        } catch (_: Exception) {
            0
        }
        if (frameIndex >= frameCount) {
            throw RpcException(INVALID_PARAMS, "frame_index out of range: $frameIndex")
        }

        val frame = try {
            thread.frame(frameIndex)
        } catch (e: Exception) {
            throw RpcException(INTERNAL_ERROR, "Failed to inspect frame: ${e.message ?: "unknown"}")
        }

        val budget = TokenBudget(tokenBudget)
        val locals = serializeLocals(
            frame = frame,
            budget = budget,
            objectIdProvider = objectIdProvider,
            mapping = mapping,
        )
        return buildJsonObject {
            put("locals", locals)
            put("token_usage_estimate", budget.tokenUsageEstimate())
            put("truncated", budget.truncated)
        }
    }

    fun inspectValue(
        value: Value?,
        depth: Int = 1,
        tokenBudget: Int = TokenBudget.DEFAULT_MAX_TOKENS,
        objectIdProvider: (ObjectReference) -> String = noopObjectIdProvider,
        mapping: ProguardMapping? = null,
    ): JsonObject {
        if (depth < 0) {
            throw RpcException(INVALID_PARAMS, "depth must be >= 0")
        }

        val budget = TokenBudget(tokenBudget)
        val serialized = serializeValue(
            value = value,
            budget = budget,
            depth = depth,
            objectIdProvider = objectIdProvider,
            mapping = mapping,
            visited = emptySet(),
        )
        return buildJsonObject {
            put("value", serialized)
            put("token_usage_estimate", budget.tokenUsageEstimate())
            put("truncated", budget.truncated)
        }
    }

    private fun serializeLocals(
        frame: StackFrame,
        budget: TokenBudget,
        objectIdProvider: (ObjectReference) -> String,
        mapping: ProguardMapping?,
    ): JsonElement {
        val variables = try {
            frame.visibleVariables()
        } catch (_: AbsentInformationException) {
            return buildJsonArray { }
        } catch (_: Exception) {
            return buildJsonArray { }
        }

        return buildJsonArray {
            for (variable in variables) {
                val typeName = mapping?.deobfuscateTypeName(variable.typeName()) ?: variable.typeName()
                val overhead = variable.name().length + typeName.length + 24
                if (!budget.tryConsume(overhead)) {
                    budget.markTruncated()
                    break
                }

                val value = try {
                    frame.getValue(variable)
                } catch (_: Exception) {
                    null
                }

                add(buildJsonObject {
                    put("name", variable.name())
                    put("type", typeName)
                    put(
                        "value",
                        serializeValue(
                            value = value,
                            budget = budget,
                            depth = 1,
                            objectIdProvider = objectIdProvider,
                            mapping = mapping,
                            visited = emptySet(),
                        ),
                    )
                })
            }
        }
    }

    private fun serializeValue(
        value: Value?,
        budget: TokenBudget,
        depth: Int,
        objectIdProvider: (ObjectReference) -> String,
        mapping: ProguardMapping?,
        visited: Set<Long>,
    ): JsonElement {
        if (value == null) {
            budget.tryConsume(4)
            return JsonNull
        }

        return when (value) {
            is PrimitiveValue -> serializePrimitive(value, budget)
            is StringReference -> serializeString(value, budget)
            is ArrayReference -> serializeArray(
                value = value,
                budget = budget,
                depth = depth,
                objectIdProvider = objectIdProvider,
                mapping = mapping,
                visited = visited,
            )
            is ObjectReference -> serializeObject(
                value = value,
                budget = budget,
                depth = depth,
                objectIdProvider = objectIdProvider,
                mapping = mapping,
                visited = visited,
            )
            else -> serializeFallback(value.toString(), budget)
        }
    }

    private fun serializePrimitive(value: PrimitiveValue, budget: TokenBudget): JsonElement {
        val primitive: JsonElement = when (value) {
            is CharValue -> JsonPrimitive(value.value().toString())
            else -> JsonPrimitive(value.toString())
        }
        budget.tryConsume(primitive.toString().length)
        return primitive
    }

    private fun serializeString(value: StringReference, budget: TokenBudget): JsonElement {
        val full = value.value()
        val text = full.take(maxStringLength)
        if (text.length < full.length) {
            budget.markTruncated()
        }
        budget.tryConsume(text.length + 2)
        return JsonPrimitive(text)
    }

    private fun serializeArray(
        value: ArrayReference,
        budget: TokenBudget,
        depth: Int,
        objectIdProvider: (ObjectReference) -> String,
        mapping: ProguardMapping?,
        visited: Set<Long>,
    ): JsonElement {
        val objectId = objectIdProvider(value)
        val rawClassName = value.referenceType().name()
        val className = mapping?.deobfuscateClass(rawClassName) ?: rawClassName
        val nextVisited = visited + value.uniqueID()

        if (depth <= 0) {
            budget.tryConsume(20)
            return buildJsonObject {
                if (objectId.isNotEmpty()) {
                    put("object_id", objectId)
                }
                put("class", className)
                put("length", value.length())
            }
        }

        val length = value.length()
        val shownCount = minOf(length, maxCollectionItems)
        val values: List<Value?> = try {
            value.getValues(0, shownCount)
        } catch (_: Exception) {
            emptyList()
        }
        if (length > values.size) {
            budget.markTruncated()
        }

        return buildJsonObject {
            if (objectId.isNotEmpty()) {
                put("object_id", objectId)
            }
            put("class", className)
            put("length", length)
            put("items", buildJsonArray {
                for (item in values) {
                    add(
                        serializeValue(
                            value = item,
                            budget = budget,
                            depth = depth - 1,
                            objectIdProvider = objectIdProvider,
                            mapping = mapping,
                            visited = nextVisited,
                        ),
                    )
                }
            })
        }
    }

    private fun serializeObject(
        value: ObjectReference,
        budget: TokenBudget,
        depth: Int,
        objectIdProvider: (ObjectReference) -> String,
        mapping: ProguardMapping?,
        visited: Set<Long>,
    ): JsonElement {
        val uniqueId = value.uniqueID()
        val rawClassName = value.referenceType().name()
        val className = mapping?.deobfuscateClass(rawClassName) ?: rawClassName
        if (visited.contains(uniqueId)) {
            return buildJsonObject {
                val objectId = objectIdProvider(value)
                if (objectId.isNotEmpty()) {
                    put("object_id", objectId)
                }
                put("class", className)
                put("circular", true)
            }
        }

        if (!budget.tryConsume(className.length + 12)) {
            return buildJsonObject {
                val objectId = objectIdProvider(value)
                if (objectId.isNotEmpty()) {
                    put("object_id", objectId)
                }
                put("class", className)
            }
        }

        val objectId = objectIdProvider(value)
        if (isListLike(className)) {
            val listLike = serializeListLike(
                value = value,
                budget = budget,
                depth = depth,
                objectIdProvider = objectIdProvider,
                mapping = mapping,
                visited = visited + uniqueId,
            )
            if (listLike != null) {
                return listLike
            }
        }

        if (depth <= 0) {
            return buildJsonObject {
                if (objectId.isNotEmpty()) {
                    put("object_id", objectId)
                }
                put("class", className)
            }
        }

        val fields = value.referenceType().allFields().filter { !it.isStatic }
        val shownFields = fields.take(maxObjectFields)
        if (fields.size > shownFields.size) {
            budget.markTruncated()
        }

        return buildJsonObject {
            if (objectId.isNotEmpty()) {
                put("object_id", objectId)
            }
            put("class", className)
            put("fields", buildJsonObject {
                for (field in shownFields) {
                    if (!budget.tryConsume(field.name().length + 8)) {
                        budget.markTruncated()
                        break
                    }
                    val fieldValue = try {
                        value.getValue(field)
                    } catch (_: Exception) {
                        null
                    }
                    put(
                        mapping?.deobfuscateField(rawClassName, field.name()) ?: field.name(),
                        serializeValue(
                            value = fieldValue,
                            budget = budget,
                            depth = depth - 1,
                            objectIdProvider = objectIdProvider,
                            mapping = mapping,
                            visited = visited + uniqueId,
                        ),
                    )
                }
            })
        }
    }

    private fun serializeListLike(
        value: ObjectReference,
        budget: TokenBudget,
        depth: Int,
        objectIdProvider: (ObjectReference) -> String,
        mapping: ProguardMapping?,
        visited: Set<Long>,
    ): JsonElement? {
        val fields = value.referenceType().allFields()
        val sizeField = fields.firstOrNull { it.name() == "size" } ?: return null
        val rawSize = try {
            value.getValue(sizeField)
        } catch (_: Exception) {
            null
        }
        val length = (rawSize as? IntegerValue)?.value() ?: -1

        val dataField = fields.firstOrNull { it.name() == "elementData" } ?: return null
        val rawData = try {
            value.getValue(dataField)
        } catch (_: Exception) {
            null
        }
        val backingArray = rawData as? ArrayReference ?: return null

        val backingLength = backingArray.length()
        val logicalLength = if (length >= 0) minOf(length, backingLength) else backingLength
        val shownCount = minOf(logicalLength, maxCollectionItems)
        val shown: List<Value?> = try {
            backingArray.getValues(0, shownCount)
        } catch (_: Exception) {
            emptyList()
        }
        if (logicalLength > shown.size) {
            budget.markTruncated()
        }

        return buildJsonObject {
            val objectId = objectIdProvider(value)
            if (objectId.isNotEmpty()) {
                put("object_id", objectId)
            }
            val rawClassName = value.referenceType().name()
            put("class", mapping?.deobfuscateClass(rawClassName) ?: rawClassName)
            put("length", logicalLength)
            put("items", buildJsonArray {
                for (item in shown) {
                    add(
                        serializeValue(
                            value = item,
                            budget = budget,
                            depth = depth - 1,
                            objectIdProvider = objectIdProvider,
                            mapping = mapping,
                            visited = visited,
                        ),
                    )
                }
            })
        }
    }

    private fun serializeFallback(text: String, budget: TokenBudget): JsonElement {
        val value = text.take(maxStringLength)
        budget.tryConsume(value.length + 2)
        return JsonPrimitive(value)
    }

    private fun isListLike(className: String): Boolean {
        return className.startsWith("java.util.") && className.contains("List")
    }
}
