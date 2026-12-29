package com.fengxiang.healthbridge.strength

import kotlinx.serialization.json.*

internal data class Summary(val minute: String, val duration: Int, val exercises: Int, val sets: Int)

internal object StrengthParser {
    private val count = Regex("""(\d+)\s*组""")
    private val weight = Regex("""(\d+(?:\.\d+)?)\s*(?:kg|公斤|千克)""",RegexOption.IGNORE_CASE)
    private val name = Regex("""[\w一-鿿][\w一-鿿 ·（）()、./-]{0,79}""")

    fun seconds(s: String): Int {
        require(s.matches(Regex("""(?:\d+:)?\d{1,3}:[0-5]\d""")))
        return s.split(":").fold(0) { sum, n -> sum*60+n.toInt() }
    }

    fun summary(text: List<String>): Summary {
        fun before(key: String, unit: Boolean=false): String {
            val i = text.indexOf(key)
            require(i>0)
            return text[i - if (unit) 2 else 1]
        }
        require(text.any { it.contains("力量训练") })
        val minute = text.single { it.matches(Regex("""\d{4}-\d\d-\d\d \d\d:\d\d""")) }
        return Summary(minute, seconds(before("时长")), before("训练动作数",true).toInt(),
            before("训练组数",true).toInt())
    }

    // Only accept the complete historical table. Never treat plan fields or a partially
    // rendered Compose list as observations. The duration of a set cannot be inferred.
    fun parse(s: Summary, text: List<String>): JsonObject {
        require(text.first()=="训练动作列表" && s.sets in 1..500 && s.exercises in 1..100)
        val data = mutableListOf<JsonObject>()
        var p = 1
        for (exercise in 1..s.exercises) {
            val title = text[p++]
            require(title.matches(name))
            val size = count.matchEntire(text[p++])!!.groupValues[1].toInt()
            require(size in 1..s.sets)
            require(text.subList(p,p+3)==listOf("组","休息","次数"))
            p += 3
            val hasWeight = text[p]=="重量"
            if (hasWeight) p++
            for (i in 1..size) {
                require(text[p++].toInt()==i)
                val rest = text[p++].takeUnless { it=="--" || it=="-" }?.let(::seconds)
                val reps = text[p++].toInt()
                require(reps in 1..9999 && (rest==null || rest in 0..s.duration))
                val label = if (hasWeight) text[p++] else null
                val kg = label?.let { weight.matchEntire(it)?.groupValues?.get(1)?.toDouble() }
                require(label in listOf(null,"自重","--","-") || kg!=null)
                data += buildJsonObject {
                    put("exercise_index",exercise)
                    put("exercise_name",title)
                    put("exercise_sets",size)
                    put("set_index",i)
                    put("actual_repetitions",reps)
                    put("weight_label", label)
                    put("weight_kg",kg)
                    put("rest_duration_s",rest)
                    put("completion_status","recorded")
                }
            }
        }
        require(data.size==s.sets && p==text.size)
        return buildJsonObject {
            put("minute",s.minute)
            put("duration_s",s.duration)
            put("exercise_count",s.exercises)
            put("set_count",s.sets)
            put("sets",JsonArray(data))
            put("source","oppo_ui")
            put("extraction_method","accessibility_node")
        }
    }
}
