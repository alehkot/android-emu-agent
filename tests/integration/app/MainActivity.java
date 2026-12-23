package dev.androidemu.fixture;

import android.app.Activity;
import android.os.Bundle;
import android.os.SystemClock;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;

/** Screens for test_e2e.py, chosen with {@code am start --ei page N}. "Last:" names the last press. */
public class MainActivity extends Activity {
  private LinearLayout screen;
  private TextView last;

  @Override
  protected void onCreate(Bundle state) {
    super.onCreate(state);
    last = new TextView(this);
    last.setText("Last: none");
    screen = new LinearLayout(this);
    screen.setOrientation(LinearLayout.VERTICAL);
    screen.setPadding(40, 300, 40, 40);
    screen.addView(last);
    setContentView(screen);

    switch (getIntent().getIntExtra("page", 0)) {
      case 0:
        field("Email");
        field("Password");
        button("Sign In", () -> {});
        button("Crash", () -> { throw new IllegalStateException("fixture crash"); });
        button("Hang", () -> SystemClock.sleep(20_000));
        break;
      case 1:
        button("Cancel", () -> {});
        button("Next", () -> {}).setId(android.R.id.button1);
        break;
      case 3:
        throw new IllegalStateException("fixture crash in onCreate");
      default: // Page 1's layout and ids, so "Pay now" sits where "Next" was, with the same id.
        button("Edit", () -> {});
        button("Pay now", () -> {}).setId(android.R.id.button1);
    }
  }

  private void field(String hint) {
    EditText field = new EditText(this);
    field.setHint(hint);
    field.setSingleLine(true);
    screen.addView(field);
  }

  private Button button(String label, Runnable action) {
    Button button = new Button(this);
    button.setText(label);
    button.setAllCaps(false); // Older themes capitalize button labels.
    button.setOnClickListener(view -> {
      last.setText("Last: " + label);
      action.run();
    });
    screen.addView(button);
    return button;
  }
}
