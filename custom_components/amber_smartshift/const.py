"""Constants and GraphQL documents for the Amber SmartShift integration."""
from __future__ import annotations

from datetime import timedelta

DOMAIN = "amber_smartshift"
NAME = "Amber SmartShift"

AMBER_GRAPHQL_URL = "https://backend.amber.com.au/graphql"
AMBER_ENV = "prod"

COGNITO_REGION = "ap-southeast-2"
COGNITO_USER_POOL_ID = "ap-southeast-2_vPQVymJLn"
COGNITO_CLIENT_ID = "11naqf0mbruts1osrjsnl2ee1"
COGNITO_IDP_URL = f"https://cognito-idp.{COGNITO_REGION}.amazonaws.com/"

DEFAULT_SCAN_INTERVAL = timedelta(seconds=60)
DEFAULT_OVERRIDE_DURATION_MINUTES = 60

CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_SITE_ID = "site_id"
CONF_SITE_NAME = "site_name"
CONF_ID_TOKEN = "id_token"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_TOKEN_EXPIRES_AT = "token_expires_at"
CONF_SCAN_INTERVAL = "scan_interval"

OVERRIDE_CHARGE = "charge"
OVERRIDE_DISCHARGE = "discharge"
OVERRIDE_PRESERVE = "preserve-charge"
OVERRIDE_SELF_CONSUME = "self-consume"

OVERRIDE_VALUES = [
    OVERRIDE_CHARGE,
    OVERRIDE_DISCHARGE,
    OVERRIDE_PRESERVE,
    OVERRIDE_SELF_CONSUME,
]

ACTIVITY_LEVELS = [
    "patient",
    "balanced",
    "active",
]

STRATEGY_PROFILES = [
    "conservative",
    "balanced",
    "aggressive",
]

QUERY_SETTINGS_SITES = """
query Settings($siteId: String) {
  whoami
  settings(siteId: $siteId) {
    selectedSiteId
    siteIds
    sites {
      siteId
      siteStatus
      fullAddress
      siteName
      nmi
    }
  }
}
"""

# Combined read query matching exact fields used by the Amber mobile app v6.33.0
QUERY_SMARTSHIFT_STATE = """
query SmartShiftState(
  $siteId: String
  $env: String!
  $showSolarPrice: Boolean
  $numberOfPrevFiveMinPeriods: Float
) {
  smartshiftExperience(siteId: $siteId, env: $env) {
    batteryEnrolled
    solarEnrolled
    evEnrolled
    evDevicesEnrolled
  }
  smartshiftBatteryStrategyConfig(siteId: $siteId) {
    siteId
    configId
    status
    solverStrategyName
    profile
    globalKillswitchEnabled
  }
  smartshiftUserSettings(siteId: $siteId) {
    solarCurtailment {
      enabled
      supported
      supportedCurtailmentTypes
    }
    battery {
      entityId
      minReserveLevel {
        value
        editable
      }
    }
  }
  smartshift {
    batterySetting(siteId: $siteId) {
      siteId
      configs {
        siteId
        configId
      }
      selectedConfigId
    }
    automationSettings(siteId: $siteId) {
      activityLevel
      batteryModeSetupRequired
      batteryStrategyProfileMigrated
      batteryStrategyProfileMigrationUnsupportedReason
      flow
      homeReserveLevelPercent
      outageReserveLevels {
        entityId
        valuePercent
      }
    }
    batteryReserveCapabilities(siteId: $siteId) {
      batteries {
        entityId
        tier
        currentMinimumReserveLevelPercent
        recommendedOutageReservePercent
        nominalCapacityWh
        minimumDischargeCommandLevelPercent
      }
    }
    live(siteId: $siteId) {
      sitePowerW
      solarPowerW
      fixedLoadPowerW
      batteryPowerW
      batteryEnergyWh
      batteryMaxEnergyWh
      powerState
      powerStateDescription
      powerStateAction
      powerStateActionTitle
      powerStateActionDescription
      stateOfChargePercentage
      currentGeneralUsagePrice
      currentFeedInPrice
      currentRenewablePercentage
      liveMetrics {
        __typename
        ... on SmartShiftMetricsWithInterval {
          intervalStart
          intervalEnd
          importCostsCents
          exportEarningsCents
          totalEarningsCents
          siteImportKWh
          siteExportKWh
          siteNetKWh
          batteryImportKWh
          batteryExportKWh
          batteryNetKWh
          solarExportKWh
          fixedLoadNetKWh
          gridToFixedLoad
          solarToFixedLoad
          batteryToFixedLoad
          gridToBattery
          batteryToGrid
          solarToBattery
          solarToGrid
        }
        ... on SmartShiftDataError {
          type
          title
          message
        }
      }
    }
    plan(siteId: $siteId, env: $env) {
      powerState
      powerStateDescription
      powerStateAction
      powerStateActionTitle
      powerStateActionDescription
      stateOfChargePercentage
      forecastData {
        __typename
        ... on PastAndForecastData {
          past {
            periodStart
            periodEnd
            generalUsagePriceCents
            feedInPriceCents
            batteryEnergyWh
            batteryStateOfChargePercentage
            solarPowerW
            fixedLoadPowerW
            hasSmartShiftActivity
            actionDescriptions
            actionDecisions {
              __typename
              ... on SmartShiftBatteryActionDecision {
                entityId
                batteryAction: action
                reason
              }
              ... on SmartShiftSolarActionDecision {
                entityId
                solarAction: action
                reason
              }
            }
          }
          forecast {
            periodStart
            periodEnd
            generalUsagePriceCents
            feedInPriceCents
            generalUsageSeriesPriceCents {
              p10
              optimisationPrice
              p90
            }
            feedInSeriesPriceCents {
              p10
              optimisationPrice
              p90
            }
            batteryEnergyWh
            batteryStateOfChargePercentage
            solarPowerW
            fixedLoadPowerW
            hasSmartShiftActivity
            actionDescriptions
            actionDecisions {
              __typename
              ... on SmartShiftBatteryActionDecision {
                entityId
                batteryAction: action
                reason
              }
              ... on SmartShiftSolarActionDecision {
                entityId
                solarAction: action
                reason
              }
            }
          }
          forecastError {
            type
            title
            message
          }
        }
        ... on SmartShiftDataError {
          type
          title
          message
        }
      }
    }
    batteryOverridesInfo(siteId: $siteId) {
      effectiveOverride {
        overrideId
        value
        validFrom
        validTo
        state
        estimatedStartDate
        estimatedEndDate
        isEvOverride
      }
      duringControlSummary {
        __typename
        ... on SmartShiftDuringChargeSummary {
          liveImportPriceCents
          past {
            chargeKWh
            avgImportPriceCents
            importsFromGridKWh
            importCostCents
            finalChargePercentage
            chargeChangePercentage
          }
          forecast {
            forecastChargeKWh
            forecastAvgImportPriceCents
            forecastImportsFromGridKWh
            finalChargePercentage
            chargeChangePercentage
          }
        }
        ... on SmartShiftDuringDischargeSummary {
          liveFitCents
          past {
            dischargeKWh
            avgFitCents
            exportsToGridKWh
            exportCostCents
            finalChargePercentage
            chargeChangePercentage
          }
          forecast {
            forecastDischargeKWh
            forecastAvgFitCents
            forecastExportsToGridKWh
            finalChargePercentage
            chargeChangePercentage
          }
        }
        ... on SmartShiftDuringPreserveSummary {
          liveFitCents
          liveImportPriceCents
          past {
            avgImportPriceCents
            importsFromGridKWh
            importCostCents
            avgFitCents
            exportsToGridKWh
            exportCostCents
            netCostCents
            finalChargePercentage
            chargeChangePercentage
          }
        }
        ... on SmartShiftDuringSelfConsumeSummary {
          liveFitCents
          liveImportPriceCents
          past {
            avgImportPriceCents
            importsFromGridKWh
            importCostCents
            avgFitCents
            exportsToGridKWh
            exportCostCents
            netCostCents
            finalChargePercentage
            chargeChangePercentage
          }
        }
      }
    }
  }
  sitePricing(
    siteId: $siteId
    showSolarPrice: $showSolarPrice
    numberOfPrevFiveMinPeriods: $numberOfPrevFiveMinPeriods
  ) {
    generalRemark
    solarRemark
    spikeRemark
    meterWindows {
      usageType
      forecastInformation {
        start
        end
        level
        title
        message
      }
      previousPeriods {
        ...periodFields
      }
      currentPeriod {
        ...periodFields
      }
      forecastPeriods {
        ...periodFields
      }
    }
    fiveMinMeterWindows {
      usageType
      previousPeriods {
        ...periodFields
      }
      currentPeriod {
        ...periodFields
      }
      forecastPeriods {
        ...periodFields
      }
    }
  }
}

fragment periodFields on MarketPeriod {
  start
  kwhPriceInCents
  kwhPriceRange {
    minInCents
    maxInCents
  }
  mlKwhPriceInCents
  mlKwhPriceRange {
    minInCents
    maxInCents
  }
  renewablePercentage
  indicator
  demandWindow
  estimate
}
"""

QUERY_COST_AND_EARNINGS = """
query SmartShiftCostAndEarnings($siteId: String, $weekLimit: Int!, $weekOffset: Int) {
  costSoFar(siteId: $siteId) {
    from
    to
    duration
    total
    categories {
      title
      total
      type
      lineItems {
        type
        description
        rate
        quantity
        unit
        value
      }
    }
  }
  valueMetrics(siteId: $siteId, weekLimit: $weekLimit, weekOffset: $weekOffset) {
    siteId
    availableWeeks
    lifeTimeA4BValueDollars
    startOfLatestHealthyWeek
    weeks {
      index
      startOfWeek
      endOfWeek
      periodLabel
      periodLabelInShort
      isHealthy
      metricsCards {
        __typename
        ... on EarningsMetricsCard {
          weeklyEarningsCents
          monthlyEarningsCents
        }
        ... on SavingsMetricsCard {
          weeklySavingCents
          lastWeekSavingCents
          weeklyImportKwh
        }
        ... on FitMetricsCard {
          weeklyExportsKwh
          weeklyAvgFitCentsPerKwh
          monthlyAvgFitCentsPerKwh
          quarterlyAvgFitCentsPerKwh
          halfYearAvgFitCentsPerKwh
          yearAvgFitCentsPerKwh
        }
        ... on UsageMetricsCard {
          usageChannelType
          weeklyAvgUsagePriceCentsPerKwh
          monthlyAvgUsagePriceCentsPerKwh
          quarterlyAvgUsagePriceCentsPerKwh
          halfYearAvgUsagePriceCentsPerKwh
          yearAvgUsagePriceCentsPerKwh
          weeklyUsageKwh1dp
        }
        ... on CurrentBillMetricsCard {
          currentSpendThisBillPeriodDollar
          forecastBillThisBillPeriodDollars
          thisBillPeriodStartFrom
          avgUsagePriceCentsPerKwh
          hasDemandTariff
        }
        ... on MostRecentBillMetricsCard {
          monthlyBillDollar
          latestCompleteBillingPeriod
          quarterlyAvgBillDollar
        }
      }
    }
  }
  snapshots(siteId: $siteId) {
    lifetimeSavingSummary {
      averagePriceInCents
    }
    periodSummary {
      usageType
      usageKwh
      costInCents
      renewablePercentage
    }
  }
}
"""

QUERY_SITE_TARIFF_INFO = """
query SiteTariffInfo($siteId: String!) {
  siteTariffInfo(siteId: $siteId) {
    networkName
    tariffs {
      __typename
      ... on GeneralTariff {
        code
        type
        priceKWH
        description
        hasDemand
        demand {
          ...DemandFields
        }
      }
      ... on TOETariff {
        code
        type
        description
        hasDemand
        demand {
          ...DemandFields
        }
        toe {
          season
          range {
            from {
              day
              month
            }
            to {
              day
              month
            }
          }
          rules {
            day
            rules {
              period
              priceKWH
              range {
                from {
                  hour
                  minute
                }
                to {
                  hour
                  minute
                }
              }
            }
          }
        }
      }
      ... on TOUTariff {
        code
        type
        description
        hasDemand
        demand {
          ...DemandFields
        }
        tou {
          season
          range {
            from {
              day
              month
            }
            to {
              day
              month
            }
          }
          rules {
            day
            rules {
              period
              priceKWH
              range {
                from {
                  hour
                  minute
                }
                to {
                  hour
                  minute
                }
              }
            }
          }
        }
      }
      ... on BlockTariff {
        code
        type
        description
        hasDemand
        demand {
          ...DemandFields
        }
        blocks {
          block
          priceKWH
          threshold
        }
      }
    }
  }
}

fragment DemandFields on DemandSeason {
  season
  range {
    from {
      day
      month
    }
    to {
      day
      month
    }
  }
  rules {
    day
    rules {
      period
      pricePerKW
      ratePeriod
      unit
      range {
        from {
          hour
          minute
        }
        to {
          hour
          minute
        }
      }
    }
  }
}
"""

MUTATION_ADD_BATTERY_OVERRIDE = """
mutation SmartShiftAddBatteryOverride($input: AddBatteryOverrideInput!) {
  smartshift {
    addBatteryOverride(input: $input) {
      siteId
      configId
      overrideId
      value
      validFrom
      validTo
    }
  }
}
"""

MUTATION_UPDATE_BATTERY_OVERRIDE = """
mutation SmartShiftUpdateBatteryOverride($input: UpdateBatteryOverrideInput!) {
  smartshift {
    updateBatteryOverride(input: $input) {
      siteId
      configId
      overrideId
      value
      validFrom
      validTo
    }
  }
}
"""

MUTATION_CANCEL_BATTERY_OVERRIDE = """
mutation SmartShiftCancelBatteryOverride($input: CancelBatteryOverrideInput!) {
  smartshift {
    cancelBatteryOverride(input: $input) {
      siteId
      configId
      overrideId
      value
      validFrom
      validTo
    }
  }
}
"""

MUTATION_UPDATE_DEVICE_SETTINGS = """
mutation UpdateSmartShiftDeviceSettings($input: UpdateSmartShiftDeviceSettingsInput!) {
  updateSmartShiftDeviceSettings(input: $input) {
    deviceId
    settings {
      optimisationEnabled
    }
  }
}
"""

MUTATION_TOGGLE_SOLAR_CURTAILMENT = """
mutation ToggleSolarCurtailmentStatus($input: ToggleSolarCurtailmentStatusInput!) {
  toggleSolarCurtailmentStatus(input: $input) {
    siteId
    configId
    enabled
  }
}
"""

MUTATION_UPDATE_STRATEGY_PROFILE = """
mutation SmartshiftBatteryStrategyProfileUpdate(
  $input: SmartShiftBatteryStrategyProfileUpdateInput!
) {
  smartshiftBatteryStrategyProfileUpdate(input: $input)
}
"""

MUTATION_UPDATE_AUTOMATION_SETTINGS = """
mutation UpdateSmartshiftAutomationSettings(
  $siteId: String!
  $activityLevel: SmartshiftAutomationActivityLevel!
  $homeReserveLevelPercent: Percentage!
  $outageReserveLevels: [SmartshiftAutomationOutageReserveLevelInput!]!
) {
  smartshift {
    automationSettingsUpdate(
      input: {
        siteId: $siteId
        activityLevel: $activityLevel
        homeReserveLevelPercent: $homeReserveLevelPercent
        outageReserveLevels: $outageReserveLevels
      }
    ) {
      activityLevel
      homeReserveLevelPercent
      outageReserveLevels {
        entityId
        valuePercent
      }
    }
  }
}
"""

MUTATION_UPDATE_MIN_RESERVE_LEVEL = """
mutation SmartShiftMinReserveLevelUpdate(
  $input: SmartShiftBatteryMinReserveLevelInput!
) {
  smartshiftBatteryMinReserveLevelUpdate(input: $input)
}
"""
