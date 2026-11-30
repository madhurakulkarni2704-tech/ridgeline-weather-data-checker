## 1. The visit
I would send the technician to S04 first. Its temperature difference increases during strong sunshine, reaching approximately 5°C by the final week, while the same pattern is not evident at night. This suggests possible solar heating, inadequate shielding, or incorrect sensor placement.

During the one-hour visit, I would compare its reading with a trusted thermometer in a shaded, ventilated location, inspect the radiation shield and sensor placement, and check the logger configuration. I would also inspect the rain gauge because S04 recorded substantially less rainfall than nearby stations during significant rainfall. Historical data would remain unchanged until the causes were verified. S07 would be my next priority because its wind-speed readings changed after an anemometer replacement.

## 2. My least certain call
My least certain decision is the proposed correction for S07 wind speed. After 26 March, readings appear to be approximately 28% of their previous level, close to a factor of (1/3.6). The anemometer replacement makes a configuration change plausible, but the instrument model, units, scaling factor, and exact replacement time are unconfirmed.

I would request the replacement instrument's model or label and configuration record before applying any correction. Until then, the factor of 3.6 remains provisional, and the original readings should be preserved.

## 3. Where the AI was wrong
An initial pressure rule flagged changes of at least 5 hPa within one hour when other stations showed no similar change. S01 was flagged approximately 13 times, suggesting false positives because the fixed threshold did not account for its normal pressure behaviour. I refined the approach to consider station history and comparisons with other stations.

The initial rain-gauge rule also flagged several stations during small rainfall events. I refined it to focus on cases where nearby stations recorded significant rainfall but S04 recorded substantially less or missed the event. These changes show that AI-generated rules must be tested against actual observations; a flag indicates a possible issue, not proof of sensor failure.

## 4. Next year: 500 stations, nobody reads every flag

For 500 stations, I would generate consistent flags containing severity, evidence, confidence, and recommended action. I would prioritise issues by likely impact, duration, and affected readings, while comparing stations with their historical behaviour and suitable nearby stations.

I would group repeated alerts, remove duplicates, monitor false-positive rates, and send high-impact or uncertain cases for human review. The system must not silently delete data, overwrite readings, or apply unverified corrections. Every approved change should preserve the original value, supporting evidence, reason, and audit history.

## 5. By hand: when is the sun highest at S04 on 20 March 2025?
S04's longitude is 105.146° west. Since Earth rotates approximately 15° per hour:
105.146 ÷ 15 ≈ 7.0097 hours ≈ 7 hours and 35 seconds.
Using the longitude offset, the approximate solar-noon reference on 20 March 2025 is 19:00:35 UTC, before accounting for the equation of time, which can shift apparent solar noon by several minutes. Therefore, this is an approximation, not an exact prediction.
Comparing S04's temperature readings near solar noon with sunshine indicators and nearby stations can help assess whether its warming pattern is associated with solar exposure rather than a genuine change in air temperature.
