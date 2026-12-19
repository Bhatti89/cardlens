-- CardLens analysis layer. Loaded by pipeline/etl.py after the tables.
SET search_path TO cardlens;

-- one wide row per card, what BI tools and the dashboard read
CREATE VIEW v_card AS
SELECT f.*, w.week_start, w.quarter, w.month,
       c.age, c.age_group, c.gender, c.dependent_count, c.education_level, c.marital_status,
       c.state, c.car_owner, c.house_owner, c.personal_loan, c.contact, c.job, c.income,
       c.income_group, c.satisfaction,
       f.bank_income - f.customer_acq_cost AS first_year_margin
FROM fact_card f
JOIN dim_customer c USING (client_num)
JOIN dim_week w USING (week_num);

-- weekly KPIs with week-over-week change (window functions)
CREATE VIEW v_weekly AS
WITH w AS (
    SELECT week_num, week_start, quarter,
           count(*)                         AS cards,
           sum(revenue)                     AS revenue,
           sum(bank_income)                 AS bank_income,
           sum(total_trans_amt)             AS trans_amt,
           sum(total_trans_count)           AS trans_count,
           sum(interest_earned)             AS interest,
           avg(activation_30_days::int)     AS activation_rate,
           avg(delinquent_acc::int)         AS delinquency_rate
    FROM v_card GROUP BY 1, 2, 3
)
SELECT w.*,
       revenue / nullif(lag(revenue) OVER (ORDER BY week_num), 0) - 1 AS revenue_wow,
       sum(revenue) OVER (ORDER BY week_num)                          AS revenue_cumulative,
       avg(revenue) OVER (ORDER BY week_num ROWS 3 PRECEDING)         AS revenue_4wk_avg
FROM w;

-- unit economics per card tier
CREATE VIEW v_card_tier AS
SELECT card_category,
       count(*)                                   AS cards,
       round(avg(credit_limit))                   AS avg_limit,
       round(avg(income))                         AS avg_income,
       round(avg(total_trans_amt))                AS avg_spend,
       round(avg(bank_income), 2)                 AS avg_bank_income,
       round(avg(customer_acq_cost), 2)           AS avg_acq_cost,
       round(avg(first_year_margin), 2)           AS avg_margin,
       round(avg(avg_utilization_ratio), 3)       AS avg_utilisation,
       round(avg(delinquent_acc::int), 4)         AS delinquency_rate,
       round(sum(revenue) / sum(sum(revenue)) OVER (), 4) AS revenue_share
FROM v_card GROUP BY 1;

-- revenue rank of states and the share of the top 5 (window + running total)
CREATE VIEW v_state AS
SELECT state, count(*) AS cards, sum(revenue) AS revenue,
       rank() OVER (ORDER BY sum(revenue) DESC) AS revenue_rank,
       sum(sum(revenue)) OVER (ORDER BY sum(revenue) DESC) / sum(sum(revenue)) OVER () AS cumulative_share
FROM v_card GROUP BY 1;
