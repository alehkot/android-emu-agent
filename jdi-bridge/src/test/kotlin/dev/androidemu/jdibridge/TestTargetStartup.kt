package dev.androidemu.jdibridge

import java.util.Scanner
import java.util.concurrent.Executors

/** JDWP target whose code runs once, right after its class loads, like the start of an app. */
object TestTargetStartup {
    class StartupException : RuntimeException()

    class CrashException : RuntimeException()

    class Screen(private val id: Long, private val badge: Int?) {
        private var opened = 0

        fun open(times: Int): Int {
            opened += times // LINE open
            return opened
        }
    }

    private fun add(left: Int, right: Int) = left + right

    @JvmStatic
    fun main(args: Array<String>) {
        val listener = Runnable { println("clicked") } // LINE listener
        listener.run()
        val screen = Screen(id = Long.MAX_VALUE, badge = -1)
        screen.open(1) // LINE call
        add( // LINE spread
            screen.open(2),
            screen.open(3),
        )
        object : Runnable { override fun run() = println("ran") }.run() // LINE nested
        try {
            throw StartupException()
        } catch (_: StartupException) {
            // The test only looks at the throw.
        }
        Scanner("99999999999").hasNextInt() // Java throws and catches an exception of its own here.
        // The executor catches what a task throws, only to throw it again.
        Executors.newSingleThreadExecutor().execute { throw CrashException() }
        Thread.sleep(Long.MAX_VALUE)
    }
}
