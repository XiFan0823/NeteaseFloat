// Volume-independent visual levels, before clipping/quantization. This changes
// only visual data; the captured audio and the player's volume are untouched.
class RelativeLevels {
  constructor() { this.reset(); }
  reset() { this.reference = 0; this.quietFrames = 0; this.bandReferences = []; }

  process(powers, rms, dt = 512 / 24000) {
    const peak = Math.max(0, ...powers);
    // Suppress digital silence and roughly one 16-bit quantization step.
    if (!Number.isFinite(rms) || rms < 3e-5 || peak <= 0) {
      if (++this.quietFrames >= 12) { this.reference = 0; this.bandReferences = []; }
      return powers.map(() => 0);
    }
    this.quietFrames = 0;
    const ratio = this.reference > 0 ? peak / this.reference : 0;
    if (!this.reference || ratio > 3 || ratio < 1 / 3) {
      // Large level changes (including volume slider jumps) settle at once.
      this.reference = peak;
    } else {
      // Keep short accents relative to the recent envelope, rather than
      // pinning the tallest bar to exactly one height on every frame.
      const blend = 1 - Math.exp(-Math.max(0, dt) / .22);
      this.reference += (peak - this.reference) * blend;
    }
    // Each frequency follows its own recent baseline. Bass has much more
    // absolute energy in most music; a shared maximum makes the right-hand
    // bars permanently tiny even while cymbals/voices change substantially.
    // Baselines track slowly, so real local accents remain visible.
    const follow = 1 - Math.exp(-Math.max(0, dt) / 1.4);
    return powers.map((power, i) => {
      const relative = Math.max(0, power) / this.reference;
      const previous = this.bandReferences[i];
      const baseline = previous === undefined ? relative : previous + (relative - previous) * follow;
      this.bandReferences[i] = baseline;
      const local = relative / Math.max(.001, baseline);
      // A relative floor avoids promoting absent bands/FFT leakage to full
      // height, while preserving the same response when volume changes.
      const presence = relative / (relative + .0005);
      return Math.min(.18, .09 * local ** 1.05 * Math.sqrt(presence));
    });
  }
}
module.exports = { RelativeLevels };
