package com.fengxiang.healthbridge.ui

import android.os.Bundle
import androidx.appcompat.app.AppCompatActivity
import com.fengxiang.healthbridge.databinding.ActivityRationaleBinding

class PermissionsRationaleActivity : AppCompatActivity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val binding = ActivityRationaleBinding.inflate(layoutInflater)
        setContentView(binding.root)
        binding.btnClose.setOnClickListener { finish() }
    }
}
