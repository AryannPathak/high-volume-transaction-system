# AI modules: report and viva guide

All training data is **synthetic** (generated in code, no real customers). The numbers below were measured on held-out
test data with a fixed random seed; they show the models work on this kind of data, **not** how they would perform on
real banking traffic. The AI Lab page (admin) shows the live numbers of the models running in your copy.

| # | Module | Algorithms | Where | Measured result (held-out) |
|---|---|---|---|---|
| 1 | Fraud detection | Random Forest + Isolation Forest, blended | `app/ai/fraud.py` | precision 94%, recall 82%, F1 0.88, ROC-AUC 0.998 |
| 2 | Product recommendations | item-item collaborative filtering + TF-IDF content | `app/ai/recommender.py` | hit-rate@5 67% vs 36% for "most popular" (1.9x) |
| 3 | Demand forecasting | Gradient Boosting, 14-day recursive forecast | `app/ai/forecast.py` | error (WAPE) 13.8% vs 17.6% "same as last week" and 16.9% 7-day average |
| 4 | Spending insights | StandardScaler + KMeans + regression trend + robust outlier months | `app/ai/insights.py` | 5 segments, silhouette 0.60 |
| 5 | AI assistant (extra) | TF-IDF (word + character n-grams) + Logistic Regression | `app/ai/assistant.py`, `chat.py` | 93.75% accuracy on 80 unseen phrasings, 15 intents |

## 1. Fraud detection
* **What it does:** every completed payment (transfer or order) gets a risk score from 0 to 100%. Scores above the threshold open an
  alert for the administrator, with plain-language reasons ("Sends 93% of the available balance", "Recipient account is less than a day old").
  Detection never blocks a payment; it raises alerts (the safe default for a prototype).
* **Features (11):** amount, amount vs the user's own usual payment (ratio and z-score), time of day, payments in the last 10 minutes / hour,
  new recipient, recipient account age, share of balance being sent, amount of history.
* **Why two models:** the Random Forest learns *known* fraud patterns from labelled examples. The Isolation Forest is trained only on
  *normal* behaviour and flags anything unusual, so it can catch patterns never seen before. Score = 0.7 x classifier + 0.3 x anomaly.
* **Honest evaluation:** data split into train / validation / test. The alert threshold is chosen on the validation set only; all reported
  numbers come from the untouched test set (3,000 payments, 120 fraud cases; confusion matrix TP 99, FP 6, FN 21, TN 2,874).
* **Human in the loop:** the administrator marks alerts *Fraud* or *False alarm*. Those labels are stored with their features and are added
  (with extra weight) the next time the model is retrained from the AI Lab.
* **Limits:** synthetic fraud patterns are simpler than real fraud; class imbalance (4% fraud) is handled with balanced class weights.

## 2. Product recommendations
* Item-item cosine similarity on "bought together" baskets (collaborative) plus TF-IDF similarity of product text (content), blended 0.7 / 0.3.
  The content part helps new products that nobody has bought yet (cold start).
* Used in: "Recommended for you" (shop and Insights), "Frequently bought together" (cart), and the assistant.
* Evaluation: leave-one-out. Hide one item from each held-out basket, ask for 5 recommendations, check whether the hidden item appears.
  Baseline: always recommend the most popular items.

## 3. Demand forecasting
* One global Gradient Boosting model for all products, using yesterday / 2 / 7 / 14 days ago, rolling mean and spread, weekday and trend,
  all scaled per product. Forecasts the next 14 days recursively and converts them to advice: days of stock left, reorder quantity
  (with a 20% safety margin), level CRITICAL / LOW / OK / OVERSTOCK.
* History = synthetic baseline sales (weekly pattern + trend + noise) plus real orders from the shop.
* Evaluation: train without the last 14 days, forecast them, compare with what happened, against two simple baselines.

## 4. Spending insights
* Each user is described by 8 behaviour features. KMeans groups users into segments (k chosen by silhouette score); each segment is named
  from its strongest features (e.g. "Household Planner", "Tech & Fashion Enthusiast").
* Trend: straight-line fit over the months; unusual months are detected with median / MAD and excluded, so one big purchase is not read as a trend.
* Output: persona, trend, next-month projection, category breakdown and tips.
* Note: the segments separate perfectly (adjusted Rand 1.0) because the synthetic shopper types are well separated; real people overlap more.

## 5. AI assistant
* A trained intent classifier (15 intents including an "off-topic" class) understands typos and paraphrases. Low confidence or off-topic
  questions get "I'm not sure", never a guess. Entities (order numbers, amounts, product names with typo tolerance) are extracted.
* Answers come from the signed-in user's own data only. Intent and confidence are shown under each answer.
* Honesty note: after the first measurement (84%) some everyday words (parcel, package, purchases) were added to the training phrases.
  The 80 test sentences are small and informed that choice, so treat 93.75% as an optimistic estimate.

## Likely viva questions
* **Why not just use rules for fraud?** Rules (like "amount > 10,000") miss combinations and break when behaviour changes. The model learns
  from data, uses each user's own history, and the Isolation Forest catches new patterns.
* **Why Isolation Forest?** It needs no fraud labels. It isolates unusual points quickly because anomalies need fewer random splits.
* **What do precision and recall mean here?** Precision: of the payments we flagged, how many were truly fraud (few false alarms). Recall:
  of all fraud, how much we caught.
* **How did you avoid cheating in evaluation?** Test data is never used for training or for picking the threshold.
* **Why is accuracy not used for fraud?** With 4% fraud, a model that says "never fraud" is 96% accurate and useless.
* **What if the AI fails?** Scoring runs after the payment is committed, in the background, and errors are logged only. Payments and the shop work without AI.
* **How does it improve over time?** Administrator reviews become labelled training data; retraining is one button.
* **What is cold start?** A new user or product has no history. The recommender falls back to content similarity and popularity.
* **Limitations?** Synthetic data, simulated money, simple fraud patterns, small test sets; not for real banking use.
